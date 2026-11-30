"""プロスピA Vロード自動代行 — 定数・設定

キャプチャ (capture_psp.jsonl, 2026-11-20) から読み取った
サーバ側が期待する固定値をここに集約。バージョンアップで変わる値
(app_version / app_key) は live_config.py の動的ストア側で追従する。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

ACCOUNTS_FILE = DATA_DIR / "accounts.json"
STATE_FILE = DATA_DIR / "state.json"
LOG_FILE = DATA_DIR / "bot.log"


# ---------------------------------------------------------------------------
# アプリ側の固定値 (キャプチャから観測)
# ---------------------------------------------------------------------------

class AppConfig:
    """`arb-as.mo.konami.net` にリクエストを打つためのヘッダ値群。

    `app_version` と `app_key` はアップデートで変わるため固定値ではなく
    **動的解決** する (属性アクセスのたびに最新を引くので再起動不要):

      環境変数 PSP_APP_VERSION / PSP_APP_KEY
        > live_config.json の上書き値 (version_watch の自動追従 /
          mitm フィード / キャプチャ取り込みが更新)
        > 下記デフォルト (キャプチャ 2026-11-20 時点の値)

    デフォルトの app_version はあくまで初期値。現在のストア最新は
    23.1.0 (2026-11-24) で、起動後のバージョンチェックが自動で追いつく。
    """

    _DEFAULT_APP_KEY = "7c9d0aa11e19e0dc6115da571aa450b2"
    _DEFAULT_APP_VERSION = "23.0.0"

    @property
    def endpoint(self) -> str:
        return os.environ.get(
            "PSP_ENDPOINT",
            "https://arb-as.mo.konami.net/arb/main/api/index.php")

    @property
    def app_key(self) -> str:
        import live_config
        return live_config.get_app_key(self._DEFAULT_APP_KEY)

    @property
    def app_version(self) -> str:
        import live_config
        return live_config.get_app_version(self._DEFAULT_APP_VERSION)

    lang: str = "ja"
    # Android=2, iOS=1
    platform_id: str = "2"
    user_agent: str = "PSA-Android-Pixel 6a-16-bluejay"
    content_type: str = "application/x-www-form-urlencoded;charset=utf-8"
    # d9-val-a は 1 固定
    d9_val_a: str = "1"


# ---------------------------------------------------------------------------
# Vロード運転側のチューニング
# ---------------------------------------------------------------------------

@dataclass
class RunnerConfig:
    """1台のアカウントを回すときのペーシング。

    frozen にしていないのは、Discord の /ペース変更 で稼働中に
    試合時間・試合間・長休憩を書き換えるため (pacing.py が
    RUNNER の属性を直接更新する)。


    2026-11-28 に高速化: 実サーバーで試合間ほぼ 0 秒でも FinishPennantMatch が
    正常受理されることを検証済み (3試合 22.5 秒、rem_cnt 減少・勝敗記録を確認)。
    既定は速度寄り。慎重寄りに戻したい場合は環境変数で調整できる:
      PSP_MATCH_DUR_MIN/MAX, PSP_INTER_MATCH_MIN/MAX,
      PSP_LONG_BREAK_MIN/MAX, PSP_RPC_GAP_MIN/MAX,
      PSP_MAX_MATCHES_PER_SESSION, PSP_MAX_MATCHES_PER_DAY
    """

    # 試合シミュレーション時間 (秒) — DoPennantMatch → Finish までの待機
    match_dur_min: float = 3.0
    match_dur_max: float = 8.0
    # 試合間の最小/最大待機 (秒)
    inter_match_min: float = 3.0
    inter_match_max: float = 10.0
    # N 試合ごとに長休憩 (0 = 長休憩なし。戻したいときは
    # 環境変数 PSP_LONG_BREAK_EVERY=15 のように設定する)
    long_break_every: int = 0
    long_break_min: float = 60.0    # 1 min
    long_break_max: float = 180.0   # 3 min
    # 1 セッションで回す最大試合数 (スタミナ+エナジー想定の上限)
    max_matches_per_session: int = 40
    # 1 日あたりの絶対上限
    max_matches_per_day: int = 80
    # auto_match 固定運用
    auto_match: int = 1
    # Vロード pennant_kind (キャプチャは 1 = レギュラー)
    pennant_kind: int = 1
    # ConfirmPennantMatch 既定値 (アカウントごとに上書き可)
    default_difficulty: int = 1
    default_team_id: int = 4
    # commentator_setting_bit は実機の値を流用
    commentator_setting_bit: int = 1
    # pitching 設定 (GetPennantMatch にそのまま乗る)
    setting_flag: str = "1074514515465666784"
    setting_flag2: str = "3283845123"
    # エナジー消費を使った即時回復は禁止 (BAN材料)
    use_energy_recovery: bool = False
    # API コール間に挟む最小スリープ (秒)
    min_rpc_gap: float = 0.15
    max_rpc_gap: float = 0.4


def _runner_from_env() -> RunnerConfig:
    import dataclasses as _dc
    base = RunnerConfig()
    def f(name: str) -> float | None:
        v = os.environ.get(name)
        try:
            return float(v) if v else None
        except ValueError:
            return None
    def i(name: str) -> int | None:
        v = f(name)
        return int(v) if v is not None else None
    kw: dict = {}
    for env_name, field in [
        ("PSP_MATCH_DUR_MIN", "match_dur_min"), ("PSP_MATCH_DUR_MAX", "match_dur_max"),
        ("PSP_INTER_MATCH_MIN", "inter_match_min"), ("PSP_INTER_MATCH_MAX", "inter_match_max"),
        ("PSP_LONG_BREAK_MIN", "long_break_min"), ("PSP_LONG_BREAK_MAX", "long_break_max"),
        ("PSP_RPC_GAP_MIN", "min_rpc_gap"), ("PSP_RPC_GAP_MAX", "max_rpc_gap"),
    ]:
        v = f(env_name)
        if v is not None and v >= 0:
            kw[field] = v
    for env_name, field in [
        ("PSP_MAX_MATCHES_PER_SESSION", "max_matches_per_session"),
        ("PSP_MAX_MATCHES_PER_DAY", "max_matches_per_day"),
        ("PSP_LONG_BREAK_EVERY", "long_break_every"),
    ]:
        v = i(env_name)
        if v is not None and v > 0:
            kw[field] = v
    return _dc.replace(base, **kw) if kw else base


RUNNER = _runner_from_env()
APP = AppConfig()


# ---------------------------------------------------------------------------
# .env ロード (python-dotenv が無くても落ちないように)
# ---------------------------------------------------------------------------

def load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env")


def env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name, default)
    return v if v is not None and v != "" else default
