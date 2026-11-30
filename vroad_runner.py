"""Vロード自動代行のコアループ。

キャプチャで観測した 1 試合分のコマンド順を忠実に再現:
    menu.GetMatchMenu
    pennant.GetPennantV2
    pennant.ConfirmPennantMatch       (難易度・相手)
    exhibition.GetPartner             (助っ人)
    pennant.GetPennantMatch           (試合準備)
    pennant.DoPennantMatch            (試合開始, スタミナ消費)
    user.GetExp
    pennant.FinishPennantMatch        (結果送信, auto_match=1)
    pass.monthly.GetProgressNotice

BAN 要件側のルールは config.RUNNER を参照。
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Awaitable

from config import RUNNER
from psp_client import PspClient, PspApiError
from storage import Account, AccountStore

log = logging.getLogger(__name__)


class SeasonEnd(Exception):
    """リーグ戦の試合がもう無い (シーズン終了 / プレーオフ移行) 状態。

    従来は試合 ID の推定ミスで 500 エラー無限リトライになっていた箇所を、
    明示的な「シーズン終了」として扱うための内部例外。
    """


@dataclass
class RunStats:
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    matches_done: int = 0
    matches_won: int = 0
    matches_lost: int = 0
    laps_done: int = 0
    stopped_reason: str = ""
    last_error: str = ""
    last_stamina: int | None = None
    last_energy: int | None = None
    last_medal: int | None = None
    # エナジー貯金モード用: 未受取ギフト内のエナジーと合計 (残高+未受取)
    gift_energy: int = 0
    energy_total: int = 0
    # イベント進捗 (進行状況に Vロード/野球盤/シナリオの ○/○ を出す用)
    phase: str = "Vロード"          # 今なにをしているか
    yakyuban_done: int = 0
    yakyuban_total: int = 0
    scenario_done: int = 0
    scenario_total: int = 0


@dataclass
class VroadStatus:
    """起動した自動代行 1 個の状態。discord 側から参照する。"""

    account: Account
    stats: RunStats = field(default_factory=RunStats)
    running: bool = False
    task: asyncio.Task | None = None
    _stop_flag: asyncio.Event = field(default_factory=asyncio.Event)
    on_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None
    # feed_server が更新した最新値を取り直せるようにする
    store: "AccountStore | None" = None

    def request_stop(self, reason: str = "manual") -> None:
        self.stats.stopped_reason = reason
        self._stop_flag.set()

    def should_stop(self) -> bool:
        return self._stop_flag.is_set()

    def refresh_account(self) -> Account:
        """feed で更新された token / d9_val を反映した最新 Account を返す。"""
        if self.store is None:
            return self.account
        latest = self.store.get(self.account.discord_user_id, self.account.login_id)
        if latest is not None:
            self.account = latest
        return self.account


class VroadRunner:
    """1 アカウント = 1 インスタンス。"""

    def __init__(self, status: VroadStatus):
        self.s = status
        self.a = status.refresh_account()
        self._last_round_no: int | None = None
        # farm 高速化用キャッシュ (通常代行では使わない)
        self._fx_cache: dict[str, Any] | None = None   # 次試合の confirm 済み情報
        self._fx_disabled: bool = False                # 高速経路が失敗したら今ランでは使わない
        self._partner_cache: str | None = None
        self._partner_at: int = -100
        # 消化済みキャッシュ: 難易度単位 / (難易度, チーム) 単位。
        # 試合は消化されると未消化に戻らないので、ラン中は永続でよい。
        # (以前は走査途中の印が早期 return で捨てられ、毎試合のように
        # 全難易度×全チームを confirm し直す無駄があった)
        self._diff_exhausted: set[int] = set()
        self._team_exhausted: set[tuple[int, int]] = set()

    def _is_farm(self) -> bool:
        """貯金系モードか (エナジー数値目標 or ★8まで回し切る石垢モード)。"""
        return (int(self.a.energy_target or 0) > 0
                or bool(getattr(self.a, "farm_clear", False)))

    def _is_clear_mode(self) -> bool:
        """石垢モード (★8まで消化したら完了) か。"""
        return bool(getattr(self.a, "farm_clear", False))

    async def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        if self.s.on_event:
            try:
                await self.s.on_event(kind, payload)
            except Exception:
                log.exception("on_event handler raised")

    async def _sleep_between_matches(self) -> None:
        d = random.uniform(RUNNER.inter_match_min, RUNNER.inter_match_max)
        log.info("[%s] sleep %.1fs", self.a.login_id, d)
        try:
            await asyncio.wait_for(self.s._stop_flag.wait(), timeout=d)
        except asyncio.TimeoutError:
            pass

    async def _long_break(self) -> None:
        d = random.uniform(RUNNER.long_break_min, RUNNER.long_break_max)
        await self._emit("long_break", {"seconds": d})
        try:
            await asyncio.wait_for(self.s._stop_flag.wait(), timeout=d)
        except asyncio.TimeoutError:
            pass

    async def run(self) -> None:
        self.s.running = True
        self.s.stats = RunStats()
        try:
            async with PspClient(
                login_id=self.a.login_id,
                token=self.a.token,
                device_unique_id=self.a.device_unique_id,
                d9_val=self.a.d9_val,
                user_agent=self.a.user_agent,
            ) as c:
                await c.login()
                await self._emit("login_ok", {"session": c.session.session_key[:12]})

                # 実機が login 直後に叩く補助コマンド群 (順序はキャプチャ準拠)
                try:
                    await c.set_fraud_detection(codes="2103")
                except PspApiError as e:
                    log.warning("[%s] fraud detection notice failed: %s", self.a.login_id, e)
                try:
                    intr = await c.is_interrupt(
                        setting_flag=RUNNER.setting_flag,
                        setting_flag2=RUNNER.setting_flag2,
                    )
                    ps = (intr or {}).get("pennant_status") or {}
                    if ps.get("status") == 1 and ps.get("id"):
                        # 中断中の試合が残っていると他の試合を開始できない
                        await self._resolve_interrupt(c, int(ps["id"]))
                except PspApiError as e:
                    log.warning("[%s] is_interrupt failed: %s", self.a.login_id, e)

                # 現在の Vロード状況
                farm = self._is_farm()
                pv = await c.get_pennant_v2()
                rem = pv.get("rem_cnt", 0)
                win_quota = pv.get("win_quota", 0)
                await self._emit("vroad_status", {
                    "rem_cnt": rem, "win_quota": win_quota,
                    "win": pv.get("win"), "lose": pv.get("lose"),
                    "medal": pv.get("medal"),
                })
                if farm:
                    # 貯金モード: 開始時点の残高+ギフトを確認 (到達済みなら即受取)
                    if await self._farm_check(c, force=True):
                        return
                elif rem <= 0:
                    self.s.stats.stopped_reason = "rem_cnt=0 (ノルマ達成済)"
                    return
                # 周回数カウンタ (target_laps=0 なら無制限)
                laps_target = int(self.a.target_laps or 0)
                laps_done = 0

                # ----- マッチングループ -----
                while not self.s.should_stop():
                    # 貯金モードは目標到達まで回し続けるため試合数上限の対象外
                    # (試合間ペーシングとロングブレイクは通常どおり効く)
                    if not farm:
                        if self.s.stats.matches_done >= RUNNER.max_matches_per_session:
                            self.s.stats.stopped_reason = (
                                f"セッション上限 {RUNNER.max_matches_per_session} 試合"
                            )
                            break
                        if self.a.daily_count >= RUNNER.max_matches_per_day:
                            self.s.stats.stopped_reason = (
                                f"日次上限 {RUNNER.max_matches_per_day} 試合"
                            )
                            break

                    # 毎試合の頭で最新値を取り直す (feed_server が更新していれば反映)
                    # ※ d9_val は更に AccountSession 側でもリクエスト毎に
                    #    live_config から動的解決される (d9val.resolve_d9_val)
                    latest = self.s.refresh_account()
                    if c.session is not None:
                        # 保存値の更新はフォールバック側へ渡すだけにする。
                        # 実際に送る値は AccountSession.resolve_d9_val が
                        # 一元的に解決する (直接代入すると解決値と往復して
                        # 毎試合ログが流れてしまう)。
                        c.session.set_stored_d9_val(latest.d9_val)
                        self.a = latest

                    try:
                        await self._play_one(c)
                    except SeasonEnd:
                        # リーグ戦の未消化試合が無い = シーズン終了。
                        # 難易度を進められる場合だけ続行、それ以外は正常終了。
                        self._season_switch_used = getattr(
                            self, "_season_switch_used", False)
                        if await self._on_season_end(c):
                            continue
                        break
                    except PspApiError as e:
                        self.s.stats.last_error = str(e)
                        # 一時的な応答不良 (504 等のゲートウェイ系、
                        # 接続不良) とセッション切れ (401 等) は、この後
                        # 自動で再試行/再ログインして続行するので、警告色
                        # にはせず通常ログで流す。文面にも "error" の語を
                        # 入れない (ログビューアが色付けするため)。
                        # それ以外の想定外のものだけ警告で残す。
                        if (e.status_code in (0, 401, 403, 419, 502, 503, 504)
                                or e.error_cd == 9002):
                            log.info("[%s] rpc retry (%s, status=%s)",
                                     self.a.login_id, e.command, e.status_code)
                        else:
                            log.warning("[%s] rpc error: %s", self.a.login_id, e)
                        await self._emit("rpc_error", {"error": str(e)})
                        # 認証系エラーはセッション切れのことがある
                        # (長時間の貯金モードでは約 30 分で 401 になる
                        # ことを実機確認)。再ログインして続行し、
                        # 連続で失敗したら停止する。
                        if e.status_code in (401, 403, 419) or "session" in e.msg.lower():
                            self._relogin_fails = getattr(self, "_relogin_fails", 0) + 1
                            if self._relogin_fails > 3:
                                self.s.stats.stopped_reason = "認証エラー (再ログイン失敗) → 停止"
                                break
                            try:
                                await c.login()
                                # セッションが変わったので高速経路の
                                # confirm キャッシュは破棄する
                                self._fx_cache = None
                                await self._emit("relogin_ok",
                                                 {"fails": self._relogin_fails})
                            except Exception as le:
                                log.warning("[%s] relogin failed: %s",
                                            self.a.login_id, le)
                                await asyncio.sleep(30)
                            continue
                        # それ以外は少し待って続行
                        await asyncio.sleep(10)
                        continue
                    except Exception as e:
                        self.s.stats.last_error = repr(e)
                        log.exception("[%s] unexpected", self.a.login_id)
                        self.s.stats.stopped_reason = f"例外: {e}"
                        break

                    # 1 試合消化できた = シーズンは継続中なので、
                    # シーズン終了時の難易度切替ガードを解除しておく
                    self._season_switch_used = False
                    self._relogin_fails = 0
                    # 回復済みのエラーが進行状況に残り続けないよう消す
                    # (401 セッション切れ→再ログイン成功後など)
                    self.s.stats.last_error = ""

                    # 貯金モード: 5 試合ごとに残高+ギフトを確認し、
                    # 目標に届いていればプレゼントを受取って完了する
                    if farm and await self._farm_check(c):
                        break

                    # 試合間待機
                    if self.s.should_stop():
                        break
                    if (RUNNER.long_break_every > 0
                            and self.s.stats.matches_done % RUNNER.long_break_every == 0):
                        await self._long_break()
                    else:
                        await self._sleep_between_matches()

                self.s.stats.finished_at = time.time()
                await self._emit("session_end", {
                    "matches": self.s.stats.matches_done,
                    "won": self.s.stats.matches_won,
                    "lost": self.s.stats.matches_lost,
                    "reason": self.s.stats.stopped_reason,
                })
        finally:
            self.s.running = False

    async def run_event_only(self, kind: str) -> None:
        """イベント単体代行 (顧客用)。Vロードは回さず、指定イベントだけ全クリアする。

        kind: "yakyuban" (野球盤) か "scenario" (シナリオプレイ)。
        完了したらプレゼントを一括受取して session_end を送る。
        """
        self.s.running = True
        self.s.stats = RunStats()
        try:
            async with PspClient(
                login_id=self.a.login_id,
                token=self.a.token,
                device_unique_id=self.a.device_unique_id,
                d9_val=self.a.d9_val,
                user_agent=self.a.user_agent,
            ) as c:
                await c.login()
                await self._emit("login_ok", {"session": c.session.session_key[:12]})
                try:
                    await c.set_fraud_detection(codes="2103")
                except PspApiError as e:
                    log.warning("[%s] fraud detection notice failed: %s",
                                self.a.login_id, e)
                try:
                    intr = await c.is_interrupt(
                        setting_flag=RUNNER.setting_flag,
                        setting_flag2=RUNNER.setting_flag2,
                    )
                    ps = (intr or {}).get("pennant_status") or {}
                    if ps.get("status") == 1 and ps.get("id"):
                        await self._resolve_interrupt(c, int(ps["id"]))
                except PspApiError as e:
                    log.warning("[%s] is_interrupt failed: %s", self.a.login_id, e)

                if kind == "yakyuban":
                    result = await self.run_yakyubansolo(c)
                elif kind == "scenario":
                    result = await self.run_scenarioplay(c)
                else:
                    raise ValueError(f"unknown event kind: {kind}")
                balance = await self._claim_all_gifts(c)
                await self._emit("event_done", {
                    "kind": kind, "result": result, "energy": balance,
                })
                self.s.stats.stopped_reason = (
                    f"イベント全クリア完了 (エナジー残高 {balance})")
                self.s.stats.finished_at = time.time()
                await self._emit("session_end", {
                    "matches": self.s.stats.matches_done,
                    "won": self.s.stats.matches_won,
                    "lost": self.s.stats.matches_lost,
                    "reason": self.s.stats.stopped_reason,
                })
        except Exception as e:
            self.s.stats.last_error = repr(e)
            self.s.stats.stopped_reason = f"例外: {e}"
            log.exception("[%s] event_only unexpected", self.a.login_id)
            await self._emit("session_end", {
                "matches": self.s.stats.matches_done,
                "won": self.s.stats.matches_won,
                "lost": self.s.stats.matches_lost,
                "reason": self.s.stats.stopped_reason,
            })
        finally:
            self.s.running = False

    # ------------------------------------------------------------------
    # 1 試合分の RPC シーケンス
    # ------------------------------------------------------------------
    async def _play_one(self, c: PspClient) -> None:
        farm = self._is_farm()
        # farm 高速経路: 同じ難易度の連続試合では、前回の confirm 結果を
        # 使い回して GetPennantV2 + Confirm を省略する (試合は ID 順に
        # 1 つずつ解放されるため、次試合は detail の次の ID で確定する)。
        # do() が失敗したら通常経路に戻す (この後の SeasonEnd 処理で
        # キャッシュを捨て、次回は通常経路で取り直す)。
        if farm and self._fx_cache and not self._fx_disabled:
            confirm = self._fx_cache["confirm"]
            pennant_match_id = self._fx_cache["next_id"]
            fixture_diff = self._fx_cache["difficulty"]
            return await self._play_one_body(
                c, farm, confirm, pennant_match_id, fixture_diff, fast=True)
        # メニュー画面を 1 回触る (実機の自然な遷移。farm では省略して高速化)
        if not farm:
            menu = await c.get_match_menu()
        pv = await c.get_pennant_v2()

        # 周回完了検知: latest_round_no が増えたら 1 周完了
        cur_round = int(pv.get("latest_round_no") or 0)
        if self._last_round_no is not None and cur_round > self._last_round_no:
            self.s.stats.laps_done = (self.s.stats.laps_done or 0) + 1
            await self._emit("lap_done", {
                "laps_done": self.s.stats.laps_done,
                "laps_target": self.a.target_laps,
                "round_no": cur_round,
            })
            if self.a.target_laps and self.s.stats.laps_done >= self.a.target_laps:
                self.s.stats.stopped_reason = f"目標 {self.a.target_laps} 周達成"
                self.s.request_stop("laps_target reached")
                return
        self._last_round_no = cur_round

        if not farm and pv.get("rem_cnt", 0) <= 0:
            self.s.stats.stopped_reason = "rem_cnt=0 到達"
            self.s.request_stop("rem_cnt=0")
            return

        # 試合準備: 次の対戦相手 (pv.next_team_id) から順に confirm し、
        # pennantDetail の「未消化 (result=0) かつ 未ロック」な最初の試合を
        # 次の試合として選ぶ。難易度ごとに試合 ID の採番が違う
        # (★1=101〜, ★2=201〜) ため、ID の推定ではなく
        # サーバーが返す detail を正とする (2026-11-28 実機検証)。
        # 貯金モードでは難易度 1→8 を順に走査し、全難易度の試合を
        # 消化していく。どこにも未消化の試合が無ければシーズン終了。
        confirm, pennant_match_id, fixture_diff = await self._pick_next_fixture(c, pv)
        return await self._play_one_body(
            c, farm, confirm, pennant_match_id, fixture_diff, fast=False)

    async def _play_one_body(self, c: PspClient, farm: bool,
                             confirm: dict[str, Any], pennant_match_id: int,
                             fixture_diff: int, fast: bool) -> None:
        starters = confirm.get("starters", [])
        pennant_detail = confirm.get("pennantDetail", [])
        # ここで取り出せる優先選手シリアルを aplog に乗せる
        prio_player = confirm.get("priority_player_info", {}) or {}
        prio_serial = str(prio_player.get("serial_no") or self.a.priority_serial_id or "0")
        team_spirits = int(confirm.get("team_spirits") or 0)
        # 野球盤イベントの aplog 用に覚えておく
        self._last_team_spirits = team_spirits
        # mvp 用にスターターの serial_no 取得 (auto_match=1 時は starter が mvp)
        starter_serial = ""
        for s in starters:
            if isinstance(s, dict) and s.get("serial_no"):
                starter_serial = str(s["serial_no"])
                break

        # 助っ人取得 (farm では 10 試合に 1 回だけ取り直して API を減らす)
        partner_cd = None
        if (farm and self._partner_cache
                and self.s.stats.matches_done - self._partner_at < 10):
            partner_cd = self._partner_cache
        if not partner_cd:
            partner_res = await c.get_partner(jump_id=2)
            partner = partner_res.get("partner", {})
            partner_cd = partner.get("unique_cd")
            if not partner_cd:
                raise PspApiError(500, "exhibition.GetPartner", 500,
                                  "partner.unique_cd missing", partner_res)
            if farm:
                self._partner_cache = partner_cd
                self._partner_at = self.s.stats.matches_done

        # 試合準備 (サーバに現有オーダーを問い合わせ)。
        # prep の結果は finish の aplog に使うだけで、do の前提では
        # ない (実機検証済み: prep 無しで do が成功し、勝敗も記録される)。
        # farm では do と並行して投げ、1 往復ぶんの待ちを消す。
        async def _load_prep() -> dict[str, Any]:
            return await c.get_pennant_match(
                pennant_match_id=pennant_match_id,
                partner_unique_cd=partner_cd,
                setting_flag=RUNNER.setting_flag,
                setting_flag2=RUNNER.setting_flag2,
                commentator_setting_bit=RUNNER.commentator_setting_bit,
            )

        prep_task: asyncio.Task | None = None
        prep: dict[str, Any] | None = None
        if farm:
            prep_task = asyncio.create_task(_load_prep())

            def _swallow(t: asyncio.Task) -> None:
                # do 側の失敗で本体が抜けた場合に、未回収の例外で
                # ログが汚れないよう握っておく (成功時は await で使う)
                if not t.cancelled():
                    t.exception()

            prep_task.add_done_callback(_swallow)
        else:
            prep = await _load_prep()

        # 試合開始前にスタミナ確認 (必要なら回復)
        current_stamina = int(do_res_prev_action if (do_res_prev_action := self.s.stats.last_stamina) else 100)
        if current_stamina < (30 if farm else 20):
            # 自然回復 or エナジー使用 (貯金モードは常にエナジー回復を使う)
            if self.a.use_energy or farm:
                if farm:
                    await self._ensure_recovery_funds(c)
                rec = await c.use_energy_recovery()
                if rec.get("ok"):
                    log.info("[%s] energy recovery via %s", self.a.login_id, rec.get("command"))
                    await self._emit("energy_recovered", {"command": rec.get("command")})
                else:
                    # 回復失敗 → 待機フォールバック
                    wait_sec = max(20, 1200)
                    log.warning("[%s] energy recovery failed, falling back to wait %.0fs: %s",
                                self.a.login_id, wait_sec, rec.get("errors"))
                    await asyncio.sleep(wait_sec)
            else:
                # スタミナ自然回復待ち (20 分 = 1 回復なので 100 回復に 33 分、安全目に 10 分)
                wait_sec = 600
                log.info("[%s] stamina low (%d), waiting %ds", self.a.login_id, current_stamina, wait_sec)
                await self._emit("stamina_wait", {"stamina": current_stamina, "wait_sec": wait_sec})
                try:
                    await asyncio.wait_for(self.s._stop_flag.wait(), timeout=wait_sec)
                except asyncio.TimeoutError:
                    pass

        # 試合開始 (スタミナ消費)
        do_res = await c.do_pennant_match(
            pennant_match_id=pennant_match_id,
            partner_unique_cd=partner_cd,
            setting_flag=RUNNER.setting_flag,
            setting_flag2=RUNNER.setting_flag2,
            commentator_setting_bit=RUNNER.commentator_setting_bit,
        )
        if isinstance(do_res, dict) and do_res.get("error_cd"):
            if int(do_res.get("error_cd") or 0) == 2:
                # 中断中の別試合が残っている (error_cd=2, 実機検証)。
                # 畳んでから再試行する。
                try:
                    intr = await c.is_interrupt(
                        setting_flag=RUNNER.setting_flag,
                        setting_flag2=RUNNER.setting_flag2,
                    )
                    ps = (intr or {}).get("pennant_status") or {}
                    if ps.get("status") == 1 and ps.get("id"):
                        await self._resolve_interrupt(c, int(ps["id"]))
                except PspApiError:
                    pass
                do_res = await c.do_pennant_match(
                    pennant_match_id=pennant_match_id,
                    partner_unique_cd=partner_cd,
                    setting_flag=RUNNER.setting_flag,
                    setting_flag2=RUNNER.setting_flag2,
                    commentator_setting_bit=RUNNER.commentator_setting_bit,
                )
            elif self.a.use_energy or farm:
                # error_cd=1 はスタミナ不足のことがある (実機検証: action が
                # use_action 未満だと開始を拒否される)。回復して再試行。
                if farm:
                    await self._ensure_recovery_funds(c)
                await c.use_energy_recovery()
                do_res = await c.do_pennant_match(
                    pennant_match_id=pennant_match_id,
                    partner_unique_cd=partner_cd,
                    setting_flag=RUNNER.setting_flag,
                    setting_flag2=RUNNER.setting_flag2,
                    commentator_setting_bit=RUNNER.commentator_setting_bit,
                )
            if isinstance(do_res, dict) and do_res.get("error_cd"):
                if fast:
                    # 高速経路の前提 (confirm 使い回し) が崩れた。
                    # 今ランは高速経路を使わず、通常経路で取り直す。
                    self._fx_disabled = True
                    self._fx_cache = None
                raise SeasonEnd(
                    f"試合を開始できませんでした (id={pennant_match_id}, "
                    f"error_cd={do_res.get('error_cd')})")
        self.s.stats.last_stamina = do_res.get("after_action")

        if prep_task is not None:
            prep = await prep_task
        self_info = prep.get("self_info", {})
        opp_info = prep.get("npc_info", {})
        self_spirits = int(self_info.get("spirits") or team_spirits or 0)
        opp_spirits = int(opp_info.get("spirits") or 0)
        combo_self = sum(x.get("spirits", 0) for x in self_info.get("combos", []) if isinstance(x, dict))
        combo_opp = sum(x.get("spirits", 0) for x in opp_info.get("combos", []) if isinstance(x, dict))
        used_uniforms = self._collect_uniforms(self_info.get("orders", []))

        # 試合進行相当の時間 (config.RUNNER で調整可。実サーバー検証済みの範囲)
        match_dur = random.uniform(RUNNER.match_dur_min, RUNNER.match_dur_max)
        log.info("[%s] match %d simulating %.1fs", self.a.login_id, pennant_match_id, match_dur)
        try:
            await asyncio.wait_for(self.s._stop_flag.wait(), timeout=match_dur)
            # stop flag が立った → 試合は FinishPennantMatch で畳む (捨て試合として敗北送信)
        except asyncio.TimeoutError:
            pass

        # 経験値情報は実機が必ず叩いているので挟む (farm では省略)
        if not farm:
            await c.get_exp()

        # 勝敗は常時勝利で送信する (スコアだけ自然に散らす)
        my_score, opp_score, result = self._pick_outcome(self_spirits + combo_self,
                                                       opp_spirits + combo_opp)

        # aplog を組む (auto_match=1 時はカウンタ系フィールドを送らない — キャプチャ準拠)
        aplog = {
            "player_spirits": {
                "before_match_base": self_spirits,
                "combo": combo_self,
                "before_match_all": self_spirits + combo_self,
                "request": 0,
                "match_result_base": self_spirits,
                "match_result_all": self_spirits + combo_self,
            },
            "opponent_spirits": {
                "before_match_base": opp_spirits,
                "combo": combo_opp,
                "before_match_all": opp_spirits + combo_opp,
                "request": 0,
                "match_result_base": opp_spirits,
                "match_result_all": opp_spirits + combo_opp,
            },
            "auto_match": RUNNER.auto_match,
            "priority_action": 0,
            "priority_serial_id": prio_serial,
            "match_status": 1,
            "request_point": 0,
            "inning_side": 0 if RUNNER.auto_match else 1,
            "stadium": int(prep.get("stadium") or 0),
            "event_kind": 1,
            "match_count": 1,
            "used_uniforms": used_uniforms,
        }
        if RUNNER.auto_match == 0:
            # 手動時だけアクションカウントを送る
            aplog["play_count"] = 3
            aplog["action_count"] = 3
            aplog["action_batting_count"] = 1
            aplog["action_pitching_count"] = 2
            aplog["priority_action_count"] = 0
            aplog["priority_action_play_count"] = 0
            aplog["batting_count"] = 1
            aplog["pitching_count"] = 2

        fin = await c.finish_pennant_match(
            pennant_match_id=pennant_match_id,
            result=result,
            my_score=my_score,
            opp_score=opp_score,
            aplog=aplog,
            mode=1,
            pennant_kind=RUNNER.pennant_kind,
            mvp=[starter_serial] if starter_serial else ([prio_serial] if prio_serial and prio_serial != "0" else []),
            setting_flag=RUNNER.setting_flag,
            setting_flag2=RUNNER.setting_flag2,
            commentator_setting_bit=RUNNER.commentator_setting_bit if RUNNER.auto_match == 0 else 0,
        )
        # 月次パスの進捗通知は読み取りのみで、ギフト付与は試合結果で
        # 行われる (実機検証済み: 省略しても初回勝利ギフトは届く)。
        # farm では省略して 1 往復ぶん短縮する。
        if not farm:
            await c.monthly_progress_notice()

        hdr = fin.get("header", {}) or {}
        rec = fin.get("pennant_record", {}) or {}
        self.s.stats.last_stamina = hdr.get("action") or self.s.stats.last_stamina
        self.s.stats.last_energy = hdr.get("energy")
        self.s.stats.last_medal = fin.get("medal")
        self.s.stats.matches_done += 1
        if result == 1:
            self.s.stats.matches_won += 1
        elif result == 2:
            self.s.stats.matches_lost += 1

        await self._emit("match_done", {
            "match_id": pennant_match_id,
            "difficulty": fixture_diff,
            "result": result,
            "my_score": my_score,
            "opp_score": opp_score,
            "stamina": self.s.stats.last_stamina,
            "energy": self.s.stats.last_energy,
            "medal": self.s.stats.last_medal,
            "record": {"win": rec.get("win"), "lose": rec.get("lose"), "draw": rec.get("draw")},
        })

        if farm and not self._fx_disabled:
            self._update_fx_cache(confirm, pennant_match_id, fixture_diff)

    def _update_fx_cache(self, confirm: dict[str, Any], played_id: int,
                         difficulty: int) -> None:
        """farm 高速経路用: 次の試合 (detail の次の ID) をキャッシュする。"""
        detail = confirm.get("pennantDetail") or []
        ids = sorted({int(d["id"]) for d in detail
                      if isinstance(d, dict) and d.get("id")})
        nxt = next((i for i in ids if i > played_id), None)
        if nxt is None:
            self._fx_cache = None
        else:
            self._fx_cache = {"confirm": confirm, "next_id": nxt,
                              "difficulty": difficulty}

    # ------------------------------------------------------------------
    # 次の試合の特定 / エナジー貯金モード
    # ------------------------------------------------------------------
    async def _resolve_interrupt(self, c: PspClient, match_id: int) -> bool:
        """中断中の試合 (do 済み・finish 未送信) を勝利で畳んで解消する。

        解消しないと他の全試合が error_cd=2 で開始できない (実機検証)。
        ★M (id>=1001) は FinishPennantMatch が 500 になる未解決仕様の
        ため対象外 (Bot 自身は ★M の試合を開始しないので通常は起きない)。
        """
        if match_id >= 1001:
            log.warning("[%s] interrupted M-league match %d cannot be resolved",
                        self.a.login_id, match_id)
            await self._emit("interrupt_unresolved", {"match_id": match_id})
            return False
        partner_res = await c.get_partner(jump_id=2)
        partner_cd = (partner_res.get("partner") or {}).get("unique_cd")
        if not partner_cd:
            return False
        prep = await c.get_pennant_match(
            pennant_match_id=match_id,
            partner_unique_cd=partner_cd,
            setting_flag=RUNNER.setting_flag,
            setting_flag2=RUNNER.setting_flag2,
            commentator_setting_bit=RUNNER.commentator_setting_bit,
        )
        await c.get_exp()
        self_info = prep.get("self_info", {}) or {}
        opp_info = prep.get("npc_info", {}) or {}
        ss = int(self_info.get("spirits") or 0)
        os_ = int(opp_info.get("spirits") or 0)
        my_score, opp_score, result = self._pick_outcome(ss, os_)
        aplog = {
            "player_spirits": {
                "before_match_base": ss, "combo": 0, "before_match_all": ss,
                "request": 0, "match_result_base": ss, "match_result_all": ss,
            },
            "opponent_spirits": {
                "before_match_base": os_, "combo": 0, "before_match_all": os_,
                "request": 0, "match_result_base": os_, "match_result_all": os_,
            },
            "auto_match": RUNNER.auto_match,
            "priority_action": 0,
            "priority_serial_id": "0",
            "match_status": 1,
            "request_point": 0,
            "inning_side": 0 if RUNNER.auto_match else 1,
            "stadium": int(prep.get("stadium") or 0),
            "event_kind": 1,
            "match_count": 1,
            "used_uniforms": [],
        }
        fin = await c.finish_pennant_match(
            pennant_match_id=match_id,
            result=result,
            my_score=my_score,
            opp_score=opp_score,
            aplog=aplog,
            mode=1,
            pennant_kind=RUNNER.pennant_kind,
            mvp=[],
            setting_flag=RUNNER.setting_flag,
            setting_flag2=RUNNER.setting_flag2,
            commentator_setting_bit=0,
        )
        await c.monthly_progress_notice()
        hdr = fin.get("header", {}) or {}
        if hdr.get("action") is not None:
            self.s.stats.last_stamina = hdr.get("action")
        self.s.stats.matches_done += 1
        if result == 1:
            self.s.stats.matches_won += 1
        await self._emit("interrupt_resolved", {"match_id": match_id})
        return True

    async def _pick_next_fixture(self, c: PspClient, pv: dict[str, Any]):
        """次の 1 試合を選ぶ。(confirm レスポンス, 試合 ID, 難易度) を返す。

        候補チームを pv.next_team_id → 前回消化したチーム → 自チーム →
        その難易度の全チームの順に confirm し、pennantDetail の最初の
        未消化 (result=0) かつ未ロックの試合を採用する。
        未消化試合がどこにも無ければ SeasonEnd を送出する。

        エナジー貯金モードでは難易度 1→8 の順に走査する。各難易度は
        38 試合のリーグで、試合は ID 順に 1 つずつ解放される
        (pv の is_lock は新規シーズン選択用で、試合の解放とは無関係。
        2026-11-28 実機検証: ★1 完走後に ★2 以降の試合もそのまま
        消化でき、初回勝利報酬のギフトも届く)。
        """
        farm = self._is_farm()
        difficulties = list(range(1, 9)) if farm else [int(self.a.difficulty)]
        games_by_diff: dict[int, list[int]] = {}
        for d in pv.get("difficultys") or []:
            games_by_diff[int(d.get("difficulty_id") or 0)] = [
                int(g["team_id"]) for g in d.get("games") or [] if g.get("team_id")]
        if not hasattr(self, "_team_hint"):
            self._team_hint = {}
        for diff in difficulties:
            if diff in self._diff_exhausted:
                continue
            teams_all = games_by_diff.get(diff, [])
            if teams_all and all((diff, t) in self._team_exhausted
                                  for t in teams_all):
                self._diff_exhausted.add(diff)
                continue
            candidates: list[int] = []
            nxt = pv.get("next_team_id")
            if diff == int(self.a.difficulty) and nxt:
                candidates.append(int(nxt))
            hint = self._team_hint.get(diff)
            if hint and hint not in candidates:
                candidates.append(hint)
            if self.a.team_id and int(self.a.team_id) not in candidates:
                candidates.append(int(self.a.team_id))
            for tid in teams_all:
                if tid not in candidates:
                    candidates.append(tid)
            found = None
            for tid in candidates:
                if (diff, tid) in self._team_exhausted:
                    continue
                confirm = await c.confirm_pennant_match(
                    difficulty=diff,
                    team_id=tid,
                    pennant_kind=RUNNER.pennant_kind,
                )
                for fx in confirm.get("pennantDetail") or []:
                    if not fx.get("result") and not fx.get("is_lock"):
                        found = (confirm, int(fx["id"]), diff, tid)
                        break
                if found:
                    break
                # このチームの detail に未消化試合が無い = 消化済み。
                # 試合が未消化に戻ることはないのでラン中ずっと有効。
                self._team_exhausted.add((diff, tid))
            if found:
                self._team_hint[diff] = found[3]
                return found[0], found[1], found[2]
            if teams_all and all((diff, t) in self._team_exhausted
                                  for t in teams_all):
                self._diff_exhausted.add(diff)
        raise SeasonEnd(
            f"未消化の試合なし (status={pv.get('status')}, "
            f"走査した難易度={difficulties})")

    async def _account_team_id(self, c: PspClient) -> int | None:
        """gift.GetGiftList に必要なアカウントの現在チーム ID (キャッシュ)。"""
        if getattr(self, "_team_id_cache", None):
            return self._team_id_cache
        try:
            ui = await c.get_user_info()
            tid = ui.get("team_id")
            if tid:
                self._team_id_cache = int(tid)
                return self._team_id_cache
        except PspApiError as e:
            log.warning("[%s] get_user_info failed: %s", self.a.login_id, e)
        return None

    async def _refresh_energy(self, c: PspClient) -> int:
        """残高 + 未受取ギフト内エナジーを再計算し、合計を返す。

        Vロードの初回勝利報酬 (5 エナジー/勝) は残高に直接入らず
        プレゼントBOX にギフト (type=4) として届く (2026-11-28 実機検証)。
        """
        balance = int((await c.get_energy_info()).get("energy") or 0)
        unclaimed = 0
        team_id = await self._account_team_id(c)
        if team_id:
            gifts = await c.get_gift_list(team_id)
            unclaimed = sum(
                int(g.get("amount") or 0)
                for g in gifts
                if int(g.get("type") or 0) == 4
            )
        self.s.stats.last_energy = balance
        self.s.stats.gift_energy = unclaimed
        self.s.stats.energy_total = balance + unclaimed
        await self._emit("energy_progress", {
            "balance": balance,
            "gift_energy": unclaimed,
            "total": balance + unclaimed,
            "target": int(self.a.energy_target or 0),
        })
        return balance + unclaimed

    async def _claim_all_gifts(self, c: PspClient) -> int:
        """プレゼントBOX を空になるまで一括受取し、最終残高を返す。"""
        team_id = await self._account_team_id(c)
        if not team_id:
            return int((await c.get_energy_info()).get("energy") or 0)
        for _ in range(20):
            gifts = await c.get_gift_list(team_id)
            if not gifts:
                break
            ids = [int(g["gift_id"]) for g in gifts if g.get("gift_id")]
            if not ids:
                break
            for i in range(0, len(ids), 100):
                await c.receive_gifts(ids[i:i + 100])
        balance = int((await c.get_energy_info()).get("energy") or 0)
        self.s.stats.last_energy = balance
        self.s.stats.gift_energy = 0
        self.s.stats.energy_total = balance
        return balance

    async def _farm_check(self, c: PspClient, force: bool = False) -> bool:
        """エナジー貯金モードの到達判定。到達したら受取して True を返す。

        石垢モード (farm_clear) はエナジー数値では完了しない
        (★8 まで消化し切った時点で _on_season_end が完了させる)。
        ここでは進捗表示用に残高+ギフトの集計だけ更新する。
        """
        if not force and self.s.stats.matches_done % 5 != 0:
            return False
        total = await self._refresh_energy(c)
        if self._is_clear_mode():
            return False
        target = int(self.a.energy_target or 0)
        if target <= 0:
            return False
        if total < target:
            return False
        balance = await self._claim_all_gifts(c)
        self.s.stats.stopped_reason = f"エナジー目標 {target} 達成 (残高 {balance})"
        await self._emit("farm_done", {"energy": balance, "target": target})
        self.s.request_stop("energy target reached")
        return True

    async def _ensure_recovery_funds(self, c: PspClient) -> None:
        """スタミナ回復 (5 エナジー) の資金が残高に無ければギフトを受け取る。

        合計エナジー (残高 + 未受取ギフト) は変わらない。
        """
        try:
            info = await c.get_energy_info()
            if int(info.get("energy") or 0) >= 5:
                return
        except Exception:
            return
        await self._claim_all_gifts(c)

    async def _on_season_end(self, c: PspClient) -> bool:
        """消化可能な試合が無くなったときの処理。続行できる場合のみ True。"""
        await self._emit("season_end", {
            "difficulty": self.a.difficulty,
            "energy_total": self.s.stats.energy_total,
        })
        farm = self._is_farm()
        if not farm:
            self.s.stats.stopped_reason = "シーズン終了 (消化可能な試合がなくなりました)"
            return False
        # 貯金モード: まず到達判定 (届いていれば受取して完了)
        if await self._farm_check(c, force=True):
            return False
        # 新しい周回で試合がリセットされていないか、走査キャッシュを
        # 消してもう 1 度だけ確認する (リセットされていれば続行)
        self._fx_cache = None
        self._diff_exhausted = set()
        self._team_exhausted = set()
        self._team_hint = {}
        try:
            pv = await c.get_pennant_v2()
            await self._pick_next_fixture(c, pv)
        except SeasonEnd:
            if self._is_clear_mode():
                # 石垢モード: ★8 まで全難易度を消化し切った。
                # イベント (野球盤・シナリオプレイ) も全クリアしてから
                # プレゼントを一括受取する。
                yk = {"played": 0, "cleared": 0, "skipped_locked": 0}
                try:
                    yk = await self.run_yakyubansolo(c)
                except Exception as e:
                    log.warning("[%s] 野球盤イベントのクリアに失敗: %s "
                                "(Vロード完了のまま続行)", self.a.login_id, e)
                sc = {"played": 0, "cleared": 0, "skipped_locked": 0}
                try:
                    sc = await self.run_scenarioplay(c)
                except Exception as e:
                    log.warning("[%s] シナリオプレイのクリアに失敗: %s "
                                "(Vロード完了のまま続行)", self.a.login_id, e)
                balance = await self._claim_all_gifts(c)
                await self._emit("farm_done", {
                    "energy": balance, "target": 0, "cleared": True,
                    "yakyuban": yk,
                    "scenarioplay": sc,
                })
                self.s.request_stop("all difficulties cleared")
                # request_stop が理由を上書きするので、表示用の理由は後に置く
                self.s.stats.stopped_reason = (
                    f"★8まで全難易度を消化しました (エナジー残高 {balance})")
                return False
            self.s.stats.stopped_reason = (
                "全難易度の全試合を消化しましたが目標未達です "
                f"(到達 {self.s.stats.energy_total} / "
                f"目標 {int(self.a.energy_target)} エナジー)")
            await self._emit("farm_stalled", {
                "energy_total": self.s.stats.energy_total,
                "target": int(self.a.energy_target or 0),
            })
            return False
        await self._emit("farm_new_lap", {
            "energy_total": self.s.stats.energy_total,
        })
        return True

    # ------------------------------------------------------------------
    # 野球盤イベント (yakyubansolo) 全クリア
    # ------------------------------------------------------------------
    @staticmethod
    def _find_dicts_with_key(obj: Any, key: str) -> list[dict[str, Any]]:
        """obj を再帰走査し、key を持つ dict を集める (応答の形が違っても拾う)。"""
        out: list[dict[str, Any]] = []
        if isinstance(obj, dict):
            if key in obj:
                out.append(obj)
            for v in obj.values():
                out.extend(VroadRunner._find_dicts_with_key(v, key))
        elif isinstance(obj, list):
            for v in obj:
                out.extend(VroadRunner._find_dicts_with_key(v, key))
        return out

    @staticmethod
    def _extract_yakyuban_groups(top: dict[str, Any]) -> list[dict[str, Any]]:
        """TopInfo からグループ一覧を抜く。見つからなければ空リスト。"""
        groups: dict[int, dict[str, Any]] = {}
        for d in VroadRunner._find_dicts_with_key(top, "group_id"):
            try:
                gid = int(d.get("group_id") or 0)
            except (TypeError, ValueError):
                continue
            if gid and gid not in groups:
                groups[gid] = {
                    "group_id": gid,
                    "is_lock": bool(d.get("is_lock")),
                }
        return [groups[k] for k in sorted(groups)]

    @staticmethod
    def _extract_yakyuban_stages(stage_res: dict[str, Any]) -> list[dict[str, Any]]:
        """GetStage の応答からステージ一覧を抜く。見つからなければ空リスト。"""
        stages: dict[int, dict[str, Any]] = {}
        for d in VroadRunner._find_dicts_with_key(stage_res, "stage_id"):
            try:
                sid = int(d.get("stage_id") or 0)
            except (TypeError, ValueError):
                continue
            if not sid or sid in stages:
                continue
            cleared = bool(d.get("is_clear") or d.get("clear"))
            if not cleared:
                try:
                    result = d.get("result")
                    cleared = result is not None and int(result) != 0
                except (TypeError, ValueError):
                    cleared = False
            stages[sid] = {
                "stage_id": sid,
                "is_lock": bool(d.get("is_lock")),
                "cleared": cleared,
                "raw": d,
            }
        return [stages[k] for k in sorted(stages)]

    @staticmethod
    def _extract_yakyuban_missions(*sources: Any) -> list[dict[str, Any]]:
        """ボーナスミッションの mission_id を集める (最大3件)。
        見つからなければ空リスト (勝利だけ送る)。"""
        ids: list[int] = []
        for src in sources:
            for d in VroadRunner._find_dicts_with_key(src, "mission_id"):
                try:
                    mid = int(d.get("mission_id") or 0)
                except (TypeError, ValueError):
                    continue
                if mid and mid not in ids:
                    ids.append(mid)
                if len(ids) >= 3:
                    break
            if len(ids) >= 3:
                break
        return [{"mission_id": mid, "is_clear": 1} for mid in ids]

    @staticmethod
    def _fake_yakyuban_stats() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Finish 用の投球・打撃スタッツをでっち上げる (キャプチャの形に寄せる)。"""
        pitching: list[dict[str, Any]] = []
        for batter in (1, 2, 3):
            pitching.append({
                "batter_num": batter, "pitches_num": 1, "pitches_type": 0,
                "select_course": 6,
                "result_pos_x": round(random.uniform(1.5, 3.2), 6),
                "result_pos_y": round(random.uniform(5.9, 6.8), 6),
            })
        pitching.append({
            "batter_num": 1, "pitches_num": 2, "pitches_type": 0,
            "select_course": 6,
            "result_pos_x": round(random.uniform(1.5, 3.2), 6),
            "result_pos_y": round(random.uniform(5.9, 6.8), 6),
        })
        batting: list[dict[str, Any]] = []
        for batter, result in ((1, 0), (2, 3), (3, 3)):
            batting.append({
                "batter_num": batter, "batting_result": result,
                "stop_pos_x": round(random.uniform(500, 700), 6),
                "stop_pos_y": round(random.uniform(1, 20), 6),
                "stop_pos_z": round(random.uniform(-900, -600), 6),
            })
        return pitching, batting

    def _yakyuban_spirits(self, *sources: Any) -> int:
        """aplog 用のスピリッツ。Confirm/Get に無ければ Vロードの値を流用。"""
        for src in sources:
            for d in self._find_dicts_with_key(src, "team_spirits"):
                try:
                    v = int(d.get("team_spirits") or 0)
                except (TypeError, ValueError):
                    continue
                if v:
                    return v
        return int(getattr(self, "_last_team_spirits", 0) or 0)

    async def run_yakyubansolo(self, c: PspClient) -> dict[str, int]:
        """野球盤 (yakyubansolo) イベントの全クリア。

        キャプチャ準拠の流れ (2026-11-28):
          event.GetEventList → yakyubansolo.GetYakyubansoloTopInfo
          → (グループ毎) GetYakyubansoloStage
          → (未クリアのステージ毎) Confirm → ChangeMachine → Get → Do → Finish
        グループは 1〜7 (35 ステージ)。ロック中のグループはスキップする
        (日替わりで解放されるため、未解放の分は次回以降に回す)。
        戻り値: {"played": n, "cleared": n, "skipped_locked": n}
        """
        if getattr(self, "_yakyuban_done", False):
            return {"played": 0, "cleared": 0, "skipped_locked": 0}
        self._yakyuban_done = True
        self.s.stats.phase = "野球盤"
        played = 0
        cleared = 0
        skipped_locked = 0
        try:
            await c.get_event_list()
        except PspApiError as e:
            log.warning("[%s] event list failed: %s", self.a.login_id, e)
        try:
            top = await c.get_yakyubansolo_top_info()
        except PspApiError as e:
            log.warning("[%s] 野球盤イベントが取得できません: %s",
                        self.a.login_id, e)
            return {"played": 0, "cleared": 0, "skipped_locked": 0}
        log.debug("[%s] 野球盤 top keys=%s", self.a.login_id, list(top.keys()))
        groups = self._extract_yakyuban_groups(top)
        if not groups:
            # TopInfo の形が想定と違う場合は 1〜7 を順に試す
            groups = [{"group_id": i, "is_lock": False} for i in range(1, 8)]
            log.info("[%s] 野球盤 グループが読めないため 1〜7 を走査", self.a.login_id)
        # 第1段階: 全グループのステージを集めて総数とクリア済み数を確定する
        # (進行状況に安定した ○/○ を出すため)。
        todo: list[dict[str, Any]] = []
        for g in groups:
            gid = int(g.get("group_id") or 0)
            if not gid:
                continue
            if g.get("is_lock"):
                skipped_locked += 1
                log.info("[%s] 野球盤 group=%d ロック中のためスキップ",
                         self.a.login_id, gid)
                continue
            try:
                stage_res = await c.get_yakyubansolo_stage(group_id=gid)
            except PspApiError as e:
                log.info("[%s] 野球盤 group=%d の取得に失敗: %s",
                         self.a.login_id, gid, e)
                continue
            stages = self._extract_yakyuban_stages(stage_res)
            log.info("[%s] 野球盤 group=%d stages=%d", self.a.login_id, gid, len(stages))
            for st in stages:
                if st.get("is_lock"):
                    skipped_locked += 1
                    continue
                self.s.stats.yakyuban_total += 1
                if st.get("cleared"):
                    self.s.stats.yakyuban_done += 1
                else:
                    todo.append(st)
        # 第2段階: 未クリアのステージだけ回す
        for st in todo:
            sid = int(st.get("stage_id") or 0)
            if not sid:
                continue
            try:
                if await self._play_yakyuban_stage(c, sid, st):
                    cleared += 1
                    self.s.stats.yakyuban_done += 1
                played += 1
            except Exception as e:
                log.warning("[%s] 野球盤 stage=%d で停止: %s",
                            self.a.login_id, sid, e)
                break
            if self.s.should_stop():
                break
        result = {"played": played, "cleared": cleared,
                  "skipped_locked": skipped_locked}
        log.info("[%s] 野球盤 全クリア完了: %s", self.a.login_id, result)
        await self._emit("yakyuban_done", result)
        return result

    async def _play_yakyuban_stage(self, c: PspClient, stage_id: int,
                                   stage_info: dict[str, Any]) -> bool:
        """野球盤 1 ステージ分。成功すれば True。"""
        confirm = await c.confirm_yakyubansolo_match(stage_id)
        log.debug("[%s] 野球盤 stage=%d confirm keys=%s",
                  self.a.login_id, stage_id, list(confirm.keys()))
        try:
            await c.change_yakyubansolo_machine(stage_id, use_machine_no=1)
        except PspApiError as e:
            log.warning("[%s] 野球盤 stage=%d ChangeMachine 失敗: %s",
                        self.a.login_id, stage_id, e)
        prep = await c.get_yakyubansolo_match(stage_id)

        # 試合開始前にスタミナ確認 (エナジー回復は use_energy か farm のときだけ)
        current_stamina = self.s.stats.last_stamina
        if current_stamina is None:
            current_stamina = 100
        if current_stamina < 20:
            if self.a.use_energy or self._is_farm():
                if self._is_farm():
                    await self._ensure_recovery_funds(c)
                rec = await c.use_energy_recovery()
                if rec.get("ok"):
                    log.info("[%s] 野球盤 stage=%d energy recovery",
                             self.a.login_id, stage_id)
                else:
                    log.warning("[%s] 野球盤 stage=%d 回復失敗、600秒待機: %s",
                                self.a.login_id, stage_id, rec.get("errors"))
                    try:
                        await asyncio.wait_for(self.s._stop_flag.wait(), timeout=600)
                    except asyncio.TimeoutError:
                        pass
            else:
                log.info("[%s] 野球盤 stage=%d スタミナ不足 (%d)、600秒待機",
                         self.a.login_id, stage_id, current_stamina)
                try:
                    await asyncio.wait_for(self.s._stop_flag.wait(), timeout=600)
                except asyncio.TimeoutError:
                    pass

        do_res = await c.do_yakyubansolo_match(
            stage_id,
            setting_flag=RUNNER.setting_flag,
            setting_flag2=RUNNER.setting_flag2,
            commentator_setting_bit=RUNNER.commentator_setting_bit,
        )
        if isinstance(do_res, dict) and do_res.get("error_cd"):
            if int(do_res.get("error_cd") or 0) == 1 and (
                    self.a.use_energy or self._is_farm()):
                # スタミナ不足の可能性。回復して再試行。
                if self._is_farm():
                    await self._ensure_recovery_funds(c)
                await c.use_energy_recovery()
                do_res = await c.do_yakyubansolo_match(
                    stage_id,
                    setting_flag=RUNNER.setting_flag,
                    setting_flag2=RUNNER.setting_flag2,
                    commentator_setting_bit=RUNNER.commentator_setting_bit,
                )
            if isinstance(do_res, dict) and do_res.get("error_cd"):
                raise RuntimeError(
                    f"野球盤 stage={stage_id} を開始できません "
                    f"(error_cd={do_res.get('error_cd')})")
        if isinstance(do_res, dict) and do_res.get("after_action") is not None:
            self.s.stats.last_stamina = do_res.get("after_action")

        # 短い試合時間 (イベントの 1 試合は Vロードより短い)
        match_dur = random.uniform(2, 6)
        log.debug("[%s] 野球盤 stage=%d simulating %.1fs",
                  self.a.login_id, stage_id, match_dur)
        try:
            await asyncio.wait_for(self.s._stop_flag.wait(), timeout=match_dur)
        except asyncio.TimeoutError:
            pass

        missions = self._extract_yakyuban_missions(
            stage_info.get("raw"), confirm, prep)
        spirits = self._yakyuban_spirits(confirm, prep)
        stadium = 18
        for src in (prep, confirm):
            if isinstance(src, dict) and src.get("stadium"):
                try:
                    stadium = int(src["stadium"])
                    break
                except (TypeError, ValueError):
                    pass
        pitching_stats, batting_stats = self._fake_yakyuban_stats()
        aplog = {
            "player_spirits": {
                "before_match_base": spirits, "combo": 0,
                "before_match_all": spirits, "request": 0,
                "match_result_base": spirits, "match_result_all": spirits,
            },
            "opponent_spirits": {
                "before_match_base": spirits, "combo": 0,
                "before_match_all": spirits, "request": 0,
                "match_result_base": spirits, "match_result_all": spirits,
            },
            "auto_match": 0,
            "priority_action": -1,
            "priority_serial_id": "0",
            "play_count": 0,
            "batting_count": 0,
            "pitching_count": 0,
            "action_count": 0,
            "action_batting_count": 0,
            "action_pitching_count": 0,
            "priority_action_count": 0,
            "priority_action_play_count": 0,
            "match_status": 1,
            "inning_side": 0,
            "stadium": stadium,
            "event_kind": 1041,
            "match_count": 1,
            "used_uniforms": self._collect_uniforms([]),
        }
        fin = await c.finish_yakyubansolo_match(
            game_status=1,
            bonus_mission_result=missions,
            player_count=3,
            score=1,
            retry_count=0,
            pitching_stats=pitching_stats,
            batting_stats=batting_stats,
            aplog=aplog,
        )
        hdr = fin.get("header", {}) or {}
        if hdr.get("action") is not None:
            self.s.stats.last_stamina = hdr.get("action")
        self.s.stats.last_energy = hdr.get("energy")
        self.s.stats.matches_done += 1
        self.s.stats.matches_won += 1
        log.info("[%s] 野球盤 stage=%d クリア (missions=%d)",
                 self.a.login_id, stage_id, len(missions))
        return True

    # ------------------------------------------------------------------
    # シナリオプレイイベント (scenarioplay) 全クリア
    # ------------------------------------------------------------------
    #: シナリオ一覧の各要素の ID キー候補。実機の Info は scenario_infos
    #: に一覧を持ち、各要素に scenario_id が無い (2026-11-28 の実ログで
    #: scenarios=0 になったため、id 等も見るようにした)。
    _SCENARIO_ID_KEYS = ("scenario_id", "id", "scenario_info_id", "scenario_no")

    @staticmethod
    def _scenario_id_from(d: dict[str, Any]) -> int:
        """シナリオ 1 件の dict から ID を抜く。直下になければネストも見る。"""
        for key in VroadRunner._SCENARIO_ID_KEYS:
            try:
                v = d.get(key)
                if v is not None:
                    return int(v)
            except (TypeError, ValueError):
                continue
        for key in ("scenario_id", "id"):
            for sub in VroadRunner._find_dicts_with_key(d, key):
                try:
                    v = sub.get(key)
                    if v is not None:
                        return int(v)
                except (TypeError, ValueError):
                    continue
        return 0

    @staticmethod
    def _extract_scenarioplay_scenarios(info: dict[str, Any]) -> list[dict[str, Any]]:
        """Info / 詳細の応答からシナリオ一覧を抜く。見つからなければ空リスト。"""
        scenarios: dict[int, dict[str, Any]] = {}

        def _add(d: dict[str, Any]) -> None:
            sid = VroadRunner._scenario_id_from(d)
            if not sid or sid in scenarios:
                return
            cleared = bool(d.get("is_clear") or d.get("clear"))
            if not cleared:
                cs = d.get("clear_status")
                if cs is not None:
                    try:
                        cleared = int(cs) != 0
                    except (TypeError, ValueError):
                        pass
            if not cleared:
                try:
                    result = d.get("result")
                    cleared = result is not None and int(result) != 0
                except (TypeError, ValueError):
                    cleared = False
            scenarios[sid] = {
                "scenario_id": sid,
                "is_lock": bool(d.get("is_lock")),
                "cleared": cleared,
                "raw": d,
            }

        # まず scenario_infos を直接見る (実機のキー)
        infos = info.get("scenario_infos") if isinstance(info, dict) else None
        if isinstance(infos, list):
            for item in infos:
                if isinstance(item, dict):
                    _add(item)
                elif isinstance(item, int):
                    _add({"scenario_id": item})
        elif isinstance(infos, dict):
            for k, v in infos.items():
                if isinstance(v, dict):
                    _add(v)
                else:
                    try:
                        _add({"scenario_id": int(k)})
                    except (TypeError, ValueError):
                        pass
        # フォールバック: 再帰で scenario_id を持つ dict を探す
        if not scenarios:
            for d in VroadRunner._find_dicts_with_key(info, "scenario_id"):
                _add(d)
        return [scenarios[k] for k in sorted(scenarios)]

    async def run_scenarioplay(self, c: PspClient) -> dict[str, int]:
        """シナリオプレイ (scenarioplay) イベントの全クリア。

        キャプチャ準拠の流れ (2026-11-28):
          scenarioplay.GetScenarioplayInfo
          → (シナリオ毎) GetScenarioplayScenario
          → Confirm → Get → Do → Finish
        注意: Finish はキャプチャに無かったため、コマンド名・パラメータは
        Vロード / 野球盤の命名規則からの推測
        (scenarioplay.FinishScenarioplayMatch)。
        実機で失敗したらログを見て直す。
        戻り値: {"played": n, "cleared": n, "skipped_locked": n}
        """
        if getattr(self, "_scenarioplay_done", False):
            return {"played": 0, "cleared": 0, "skipped_locked": 0}
        self._scenarioplay_done = True
        played = 0
        cleared = 0
        skipped_locked = 0
        try:
            info = await c.get_scenarioplay_info()
        except PspApiError as e:
            log.warning("[%s] シナリオプレイが取得できません: %s",
                        self.a.login_id, e)
            return {"played": 0, "cleared": 0, "skipped_locked": 0}
        log.debug("[%s] シナリオプレイ info keys=%s", self.a.login_id, list(info.keys()))
        scenarios = self._extract_scenarioplay_scenarios(info)
        log.info("[%s] シナリオプレイ scenarios=%d", self.a.login_id, len(scenarios))
        if not scenarios:
            # 一覧が読めないとイベントが丸ごとスキップされてしまうため、
            # 先頭要素のキーを出して原因を特定できるようにする。
            infos = info.get("scenario_infos")
            sample = None
            if isinstance(infos, list) and infos:
                sample = infos[0]
            elif isinstance(infos, dict) and infos:
                sample = next(iter(infos.values()), None)
            keys = list(sample.keys()) if isinstance(sample, dict) else type(sample).__name__
            log.warning("[%s] シナリオプレイ一覧が読めない (total=%s)。"
                        "scenario_infos の先頭要素のキー: %s",
                        self.a.login_id, info.get("total_scenario_num"), keys)
        self.s.stats.phase = "シナリオ"
        self.s.stats.scenario_total = len(scenarios)
        self.s.stats.scenario_done = sum(1 for sc in scenarios if sc.get("cleared"))
        for sc in scenarios:
            sid = int(sc.get("scenario_id") or 0)
            if not sid:
                continue
            if sc.get("is_lock"):
                skipped_locked += 1
                continue
            if sc.get("cleared"):
                continue
            try:
                detail = await c.get_scenarioplay_scenario(scenario_id=sid)
            except PspApiError as e:
                log.info("[%s] シナリオプレイ scenario=%d の取得に失敗: %s",
                         self.a.login_id, sid, e)
                continue
            # 詳細側でクリア済み・ロック中と分かればスキップ
            detail_list = [s for s in self._extract_scenarioplay_scenarios(detail)
                           if s.get("scenario_id") == sid]
            if detail_list and detail_list[0].get("cleared"):
                self.s.stats.scenario_done += 1
                continue
            if detail.get("is_lock"):
                skipped_locked += 1
                continue
            try:
                if await self._play_scenarioplay_scenario(c, sid, sc, detail):
                    cleared += 1
                    self.s.stats.scenario_done += 1
                played += 1
            except Exception as e:
                log.warning("[%s] シナリオプレイ scenario=%d で停止: %s",
                            self.a.login_id, sid, e)
                break
            if self.s.should_stop():
                break
        result = {"played": played, "cleared": cleared,
                  "skipped_locked": skipped_locked}
        log.info("[%s] シナリオプレイ 全クリア完了: %s", self.a.login_id, result)
        await self._emit("scenarioplay_done", result)
        return result

    async def _play_scenarioplay_scenario(self, c: PspClient, scenario_id: int,
                                          scenario_info: dict[str, Any],
                                          detail: dict[str, Any]) -> bool:
        """シナリオプレイ 1 シナリオ分。成功すれば True。"""
        confirm = await c.confirm_scenarioplay_match(scenario_id)
        log.debug("[%s] シナリオプレイ scenario=%d confirm keys=%s",
                  self.a.login_id, scenario_id, list(confirm.keys()))
        prep = await c.get_scenarioplay_match(scenario_id, todaymatch=True)

        # 試合開始前にスタミナ確認 (エナジー回復は use_energy か farm のときだけ)
        current_stamina = self.s.stats.last_stamina
        if current_stamina is None:
            current_stamina = 100
        if current_stamina < 20:
            if self.a.use_energy or self._is_farm():
                if self._is_farm():
                    await self._ensure_recovery_funds(c)
                rec = await c.use_energy_recovery()
                if rec.get("ok"):
                    log.info("[%s] シナリオプレイ scenario=%d energy recovery",
                             self.a.login_id, scenario_id)
                else:
                    log.warning("[%s] シナリオプレイ scenario=%d 回復失敗、600秒待機: %s",
                                self.a.login_id, scenario_id, rec.get("errors"))
                    try:
                        await asyncio.wait_for(self.s._stop_flag.wait(), timeout=600)
                    except asyncio.TimeoutError:
                        pass
            else:
                log.info("[%s] シナリオプレイ scenario=%d スタミナ不足 (%d)、600秒待機",
                         self.a.login_id, scenario_id, current_stamina)
                try:
                    await asyncio.wait_for(self.s._stop_flag.wait(), timeout=600)
                except asyncio.TimeoutError:
                    pass

        do_res = await c.do_scenarioplay_match(
            scenario_id, todaymatch=True,
            setting_flag=RUNNER.setting_flag,
            setting_flag2=RUNNER.setting_flag2,
            commentator_setting_bit=RUNNER.commentator_setting_bit,
        )
        if isinstance(do_res, dict) and do_res.get("error_cd"):
            if int(do_res.get("error_cd") or 0) == 1 and (
                    self.a.use_energy or self._is_farm()):
                # スタミナ不足の可能性。回復して再試行。
                if self._is_farm():
                    await self._ensure_recovery_funds(c)
                await c.use_energy_recovery()
                do_res = await c.do_scenarioplay_match(
                    scenario_id, todaymatch=True,
                    setting_flag=RUNNER.setting_flag,
                    setting_flag2=RUNNER.setting_flag2,
                    commentator_setting_bit=RUNNER.commentator_setting_bit,
                )
            if isinstance(do_res, dict) and do_res.get("error_cd"):
                raise RuntimeError(
                    f"シナリオプレイ scenario={scenario_id} を開始できません "
                    f"(error_cd={do_res.get('error_cd')})")
        if isinstance(do_res, dict) and do_res.get("after_action") is not None:
            self.s.stats.last_stamina = do_res.get("after_action")

        # 試合進行相当の時間 (Vロードと同じ)
        match_dur = random.uniform(RUNNER.match_dur_min, RUNNER.match_dur_max)
        log.debug("[%s] シナリオプレイ scenario=%d simulating %.1fs",
                  self.a.login_id, scenario_id, match_dur)
        try:
            await asyncio.wait_for(self.s._stop_flag.wait(), timeout=match_dur)
        except asyncio.TimeoutError:
            pass

        # Finish は実機キャプチャ準拠: game_status / retry_count / aplog /
        # changed_game_settings のみ。scenario_id・result・スコアは送らない。
        # aplog の clear_status=1 がクリア条件の達成
        # (ホームラン・無失点など目的を問わず) を表す。
        # スピリッツは実機でも 0 (シナリオは固定チームのため)。
        aplog = {
            "player_spirits": {
                "before_match_base": 0, "combo": 0,
                "before_match_all": 0, "request": 0,
                "match_result_base": 0, "match_result_all": 0,
            },
            "opponent_spirits": {
                "before_match_base": 0, "combo": 0,
                "before_match_all": 0, "request": 0,
                "match_result_base": 0, "match_result_all": 0,
            },
            "auto_match": 0,
            "priority_action": 0,
            "priority_serial_id": "0",
            "play_count": 1,
            "batting_count": 1,
            "pitching_count": 1,
            "action_count": 1,
            "action_batting_count": 1,
            "action_pitching_count": 1,
            "priority_action_count": 0,
            "priority_action_play_count": 0,
            "clear_status": 1,
            "inning_side": 1,
            "stadium": 0,
            "event_kind": 34,
            "match_count": 1,
            "used_uniforms": self._collect_uniforms([]),
        }
        fin = await c.finish_scenarioplay_match(
            game_status=1,
            retry_count=0,
            aplog=aplog,
            changed_game_settings=0,
        )
        hdr = fin.get("header", {}) or {}
        if hdr.get("action") is not None:
            self.s.stats.last_stamina = hdr.get("action")
        self.s.stats.last_energy = hdr.get("energy")
        self.s.stats.matches_done += 1
        self.s.stats.matches_won += 1
        log.info("[%s] シナリオプレイ scenario=%d クリア",
                 self.a.login_id, scenario_id)
        return True

    # ------------------------------------------------------------------
    @staticmethod
    def _next_match_id(pv: dict[str, Any]) -> int:
        """(旧方式・参照用) Vロードの試合 ID 推定。

        ★1 リーグでは試合 ID が 101〜138 の連番であることを実機確認済みで、
        100 +消化試合数 + 1 が正しい式 (round 境界でも一致)。
        ただし難易度ごとに採番が異なるため、現在は pennantDetail から
        次の試合を取る _pick_next_fixture が正規の経路。
        """
        win = int(pv.get("win") or 0)
        lose = int(pv.get("lose") or 0)
        draw = int(pv.get("draw") or 0)
        gu = int(pv.get("giveup") or 0)
        return 100 + win + lose + draw + gu + 1

    @staticmethod
    def _collect_uniforms(orders: list[Any]) -> list[int]:
        """used_uniforms フィールド。
        実機キャプチャは両試合とも固定で [101, 201, 102, 202, ..., 112, 212] の 24 件。
        orders の個別選手情報には uniform フィールドが無いため、固定パターンを返す。
        (サーバー側は値を見てない可能性が高いが、構造は保つ)"""
        out: list[int] = []
        for i in range(1, 13):
            out.append(100 + i)   # ホーム側
            out.append(200 + i)   # ビジター側
        return out

    @staticmethod
    def _pick_outcome(self_power: int, opp_power: int) -> tuple[int, int, int]:
        """result: 1=勝ち, 2=負け, 3=引き分け。

        常時勝利を返す (河野の指定)。スコアは毎回散らして自然に見せる:
        相手 0〜5 点、自分は +1〜4 点差。spirits 差は見ない。
        """
        opp = random.randint(0, 5)
        margin = random.randint(1, 4)
        return opp + margin, opp, 1
