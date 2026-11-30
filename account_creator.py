"""プロスピA 新規アカウント発行 + 自動登録ロジック。

【発行 API 特定済み】 初回起動キャプチャ (08:23:07) で確定:

    GetSystemInfo                    # client_type=2、実機シーケンス準拠で先に 1 発
    login.Signup                     # ← 新規発行 API (本命・特定済み)
        headers: previous-step: 2, d9-session-key: null,
                 d9-val: "error:empty uc." (GameGuard 未初期化時)
        params:  device_platform_id=2, device_unique_id (新規 A02-...)
        result:  {login_id, token} をサーバが払い出す
    login.Authorize                  # 払い出された login_id + token でセッション確立

その後は create_full_account() がチュートリアル全スキップ →
trans.RegistPass で引き継ぎパスワード登録 → user.GetUserInfo から
trans_cd を抽出、までを自動で行う。

旧い候補総当たり探査 (probe_create_commands / CANDIDATE_CREATE_COMMANDS) は
Signup 特定前の名残で、診断用にだけ残してある (通常フローでは使わない)。
"""
from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

import json

from config import APP
from psp_client import AccountSession, PspApiError
from device_profiles import pick as pick_profile, DeviceProfile

log = logging.getLogger(__name__)

# 【診断用・旧探査】 login.Signup 特定前に用意した候補コマンド群。
# 通常の新規発行では使わない (login_signup が本命)。API 仕様が変わって
# Signup が動かなくなった場合の再探査用にだけ残す。
CANDIDATE_CREATE_COMMANDS: list[tuple[str, dict[str, Any]]] = [
    # libAll.so の strings から特定した命名規則候補
    ("scenario.GetStartInfo", {"device_unique_id": None, "client_type": 2}),
    ("GetStartInfo", {"device_unique_id": None, "client_type": 2}),
    ("start.GetStartInfo", {"device_unique_id": None, "client_type": 2}),
    ("account.GetStartInfo", {"device_unique_id": None, "client_type": 2}),
    # 一般的な命名パターン
    ("login.CreateAccount", {"device_unique_id": None, "client_type": 2}),
    ("account.CreateAccount", {"device_unique_id": None}),
    ("account.CreateNewUser", {"device_unique_id": None, "client_type": 2}),
    ("account.Register", {"device_unique_id": None}),
    ("login.NewAccount", {"device_unique_id": None}),
    ("login.Issue", {"device_unique_id": None}),
    ("user.CreateUser", {"device_unique_id": None}),
    ("tutorial.CreateAccount", {"device_unique_id": None}),
    ("start.Start", {"device_unique_id": None}),
]


def new_device_unique_id() -> str:
    """A02- + 32hex の新規デバイス ID を作る。"""
    return "A02-" + secrets.token_hex(16)


@dataclass
class CreateProbeResult:
    command: str
    status_code: int
    ok: bool
    login_id: str | None = None
    token: str | None = None
    raw: dict[str, Any] | None = None
    error: str | None = None


_TRANS_CD_KEYS = ("trans_cd", "transition_cd", "transition_code",
                  "takeover_cd", "takeover_code", "handover_cd", "code")
_LOGIN_ID_KEYS = ("login_id", "user_id", "psa_userid", "unique_cd", "psa-userid")
_TOKEN_KEYS = ("token", "new_token", "access_token")


def _deep_find(obj: Any, keys: tuple[str, ...]) -> str | None:
    """ネストした dict/list から候補キーの最初の文字列値を探す。"""
    if isinstance(obj, dict):
        for k in keys:
            v = obj.get(k)
            if isinstance(v, str) and v:
                return v
            if isinstance(v, (int,)) and v:
                return str(v)
        for v in obj.values():
            found = _deep_find(v, keys)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _deep_find(v, keys)
            if found:
                return found
    return None


def _extract_trans_cd(obj: Any) -> str | None:
    """レスポンスから引き継ぎコード (8文字前後の英数字) を抽出する。

    GetUserInfo の返す場所がバージョンで揺れる前提で、候補キーを深さ優先で
    走査し、形式 (6〜16文字の英数字) に合うものだけを採用する。
    """
    import re
    cand = _deep_find(obj, _TRANS_CD_KEYS)
    if cand and re.fullmatch(r"[A-Za-z0-9]{6,16}", cand):
        return cand
    return None


def _parse_signup_response(data: dict[str, Any]) -> CreateProbeResult:
    """login.Signup のレスポンス JSON を判定する (単体テスト可能な純粋関数)。"""
    sc = data.get("statusCode", 200)
    result = data.get("result") or {}
    login_id = _deep_find(result, _LOGIN_ID_KEYS) or _deep_find(data, _LOGIN_ID_KEYS)
    token = _deep_find(result, _TOKEN_KEYS) or _deep_find(data, _TOKEN_KEYS)
    if sc == 200 and login_id and token:
        return CreateProbeResult(
            command="login.Signup", status_code=200, ok=True,
            login_id=login_id, token=token, raw=result)
    err_msg = (data.get("errorMessage") or data.get("systemMessage")
               or f"statusCode={sc} result_keys={list(result) if isinstance(result, dict) else result!r}")
    return CreateProbeResult(
        command="login.Signup", status_code=sc if isinstance(sc, int) else 0,
        ok=False, error=str(err_msg),
        raw=result if isinstance(result, dict) else None)


def _new_trans_password() -> str:
    """引き継ぎパスワードを生成する。記号で弾かれないよう英数字のみ 12 文字。"""
    import string
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(12))


async def create_full_account(user_agent: str | None = None,
                               device_name: str | None = None,
                               user_name: str = "プロスピA",
                               team_id: int = 9,
                               d9_val: str = "error:empty uc.") -> dict[str, Any]:
    """アカウント完全生成: Signup → チュートリアル全スキップ → 引き継ぎPW設定 → trans_cd 取得。

    返却: {
      ok: bool,
      login_id, token, device_unique_id, user_agent, device_name,
      trans_cd, trans_password  (引き継ぎ情報),
      user_name, team_id,
      errors: list[str]  (失敗時)
    }
    """
    device_id = new_device_unique_id()
    prof = None
    if user_agent is None:
        prof = pick_profile()
        user_agent = prof.user_agent()
        if device_name is None:
            device_name = prof.model

    errors: list[str] = []
    # 1. Signup
    signup = await login_signup(d9_val=d9_val, device_unique_id=device_id,
                                 user_agent=user_agent, device_name=device_name)
    if not signup.ok:
        return {"ok": False, "errors": [f"Signup: {signup.error}"]}
    login_id = signup.login_id
    token = signup.token

    # 2. Authorize でセッション確立
    import aiohttp as _aio
    async with _aio.ClientSession() as http:
        sess = AccountSession(
            login_id=login_id, token=token, device_unique_id=device_id,
            d9_val=d9_val, http=http, user_agent=user_agent,
        )
        try:
            r = await sess.call("login.Authorize", {
                "login_id": login_id, "token": token, "device_unique_id": device_id,
            })
        except PspApiError as e:
            return {"ok": False, "errors": [f"Authorize: {e}"],
                    "login_id": login_id, "token": token}
        sess.session_key = r.get("session_key", "null")

        # 3. チュートリアル完了 (2026-11-28 実サーバーで全ステップ検証済みの手順)
        #    旧手順はパラメータ無しで呼んでいたため 11/13 が失敗していた:
        #    SetIntro は team_id 必須、ミニゲーム系 (Zone/Yama/Pitching) は
        #    is_success 必須。phase は 0→1→2→(試合分)→4→6→8→9→10 と進み、
        #    10 で完了。SetFinish は常時 409 で実フロー未使用。
        #    SetProfileTeam は phase 10 到達後のみ成功するので最後に置く
        #    (チームは SetIntro の team_id で確定)。409 は「完了済み」として
        #    失敗に数えない (再実行時の冪等性のため)。
        tut_steps = [
            ("tutorial.SetIntro",           {"team_id": team_id}),
            ("tutorial.SetUserName",        {"user_name": user_name}),
            ("tutorial.DoTutorialMatch",    {}),
            ("tutorial.SetZone",            {"is_success": 1}),
            ("tutorial.SetYama",            {"is_success": 1}),
            ("tutorial.SetPitching",        {"is_success": 1}),
            ("tutorial.SetGameStart",       {}),
            ("tutorial.SetGameEnd",         {}),
            # SetProfileTeam は SetGameEnd の後 (phase 10) でのみ成功する
            # (それ以前は常時 409 TUTORIAL_640)。2026-11-28 実機検証。
            ("tutorial.SetProfileTeam",     {"team_id": team_id}),
        ]
        tut_failed = 0
        for cmd, p in tut_steps:
            try:
                r = await sess.call(cmd, dict(p), raise_on_error=False)
                # raise_on_error=False の場合、失敗は result が空/エラー形で返る
                if isinstance(r, dict) and r.get("statusCode") not in (None, 200, 409):
                    tut_failed += 1
                    errors.append(f"{cmd}: statusCode={r.get('statusCode')} "
                                  f"{r.get('errorMessage') or ''}".rstrip())
            except PspApiError as e:
                tut_failed += 1
                errors.append(f"{cmd}: cd={e.error_cd} {e.msg!r}")
        if tut_failed:
            errors.append(f"チュートリアル {tut_failed}/{len(tut_steps)} ステップ失敗 (続行)")

        # 4. 引き継ぎパスワード設定 (結果の is_finished まで確認する)
        trans_password = _new_trans_password()
        regist_ok = False
        try:
            rp = await sess.call("trans.RegistPass", {
                "password": trans_password,
                "device_unique_id": device_id,
            }, raise_on_error=False)
            if isinstance(rp, dict) and rp.get("statusCode") in (None, 200):
                # is_finished が明示的に False の時だけ失敗扱い
                regist_ok = rp.get("is_finished", True) is not False
                if not regist_ok:
                    errors.append(f"trans.RegistPass: is_finished=False message={rp.get('message')!r}")
            elif isinstance(rp, dict):
                errors.append(f"trans.RegistPass: statusCode={rp.get('statusCode')}")
        except PspApiError as e:
            errors.append(f"trans.RegistPass: {e}")

        # 5. trans_cd 取得 — GetUserInfo を深さ走査し、取れなければ
        #    再 Authorize (セッション張り直し) してからもう 1 回だけ試す
        trans_cd = None
        for attempt in range(2):
            try:
                info = await sess.call("user.GetUserInfo", {"location": 0},
                                       raise_on_error=False)
                trans_cd = _extract_trans_cd(info)
            except PspApiError as e:
                errors.append(f"user.GetUserInfo({attempt + 1}): {e}")
            if trans_cd:
                break
            if attempt == 0:
                try:
                    r = await sess.call("login.Authorize", {
                        "login_id": login_id, "token": token,
                        "device_unique_id": device_id,
                    }, raise_on_error=False)
                    if isinstance(r, dict) and r.get("session_key"):
                        sess.session_key = r["session_key"]
                except PspApiError:
                    pass
        if not trans_cd:
            errors.append("trans_cd を GetUserInfo から取得できませんでした "
                          f"(login_id={login_id} は発行済み。アプリで引き継ぎ設定を開けば表示されます)")

    return {
        "ok": bool(trans_cd and regist_ok),
        "login_id": login_id,
        "token": token,
        "device_unique_id": device_id,
        "user_agent": user_agent,
        "device_name": device_name,
        "trans_cd": trans_cd,
        "trans_password": trans_password,
        "user_name": user_name,
        "team_id": team_id,
        "errors": errors,
    }


async def login_signup(d9_val: str = "error:empty uc.",
                       device_unique_id: str | None = None,
                       device_platform_id: int = 2,
                       user_agent: str | None = None,
                       device_name: str | None = None) -> CreateProbeResult:
    """**本物の新規発行 API**。キャプチャ 08:23:07 で判明。

    login.Signup コマンドを叩くと、サーバーが新規 login_id + token を払い出す。
    同じ device_unique_id でも試行ごとに新規発行される (回数制限あるかも)。

    実機キャプチャ由来の正確な仕様:
    - headers: device_unique_id, previous-step: 2, d9-session-key: null,
               d9-val: "error:empty uc." (GameGuard 未初期化時)
    - body params: device_platform_id, device_unique_id
    - response.result: {login_id, token}
    """
    device_unique_id = device_unique_id or new_device_unique_id()
    if user_agent is None:
        prof = pick_profile()
        user_agent = prof.user_agent()
        if device_name is None:
            device_name = prof.model
    async with aiohttp.ClientSession() as http:
        # GetSystemInfo を先に 1 発 (実機のシーケンス準拠)
        sess = AccountSession(
            login_id="", token="", device_unique_id=device_unique_id,
            d9_val=d9_val, http=http, user_agent=user_agent,
        )
        try:
            await sess.call("GetSystemInfo", {"client_type": 2})
        except PspApiError:
            pass

        # Signup 本体 — 特殊ヘッダ previous-step を付ける
        # psp_client のラッパだと通常ヘッダしか付けられないので直接 HTTP 叩く
        import json as _json
        body = _json.dumps({
            "command_name": "login.Signup",
            "params": {
                "device_platform_id": device_platform_id,
                "device_unique_id": device_unique_id,
                "app_api_count": sess.api_count,
                "app_api_error_cd": 0,
            }
        }, ensure_ascii=False).encode("utf-8")
        sess.api_count += 1
        headers = sess._headers("login.Signup")
        headers["previous-step"] = "2"
        try:
            async with http.post(APP.endpoint, headers=headers, data=body,
                                 timeout=aiohttp.ClientTimeout(total=30)) as r:
                raw = await r.read()
                text = raw.decode("utf-8", errors="replace")
                status = r.status
        except aiohttp.ClientError as e:
            return CreateProbeResult(command="login.Signup", status_code=0,
                                      ok=False, error=f"network: {e}")
        try:
            data = _json.loads(text) if text else {}
        except _json.JSONDecodeError:
            return CreateProbeResult(command="login.Signup", status_code=status,
                                      ok=False, error=f"non-json: {text[:200]}")
        parsed = _parse_signup_response(data)
        if parsed.ok:
            parsed.raw = {"login_id": parsed.login_id, "token": parsed.token,
                          "user_agent": user_agent, "device_name": device_name}
        elif parsed.status_code == 0:
            parsed.status_code = status
        return parsed


async def try_login_authorize_newdevice(d9_val: str | None = None,
                                         device_unique_id: str | None = None,
                                         token_variants: list[str] | None = None
                                        ) -> list[CreateProbeResult]:
    """【診断用・旧探査】 新規 device_unique_id + 各種 token 変種で
    login.Authorize を叩く。発行は login.Signup が本命 (login_signup 参照)。"""
    import d9val as _d9
    d9_val = d9_val or _d9.resolve_d9_val()
    device_unique_id = device_unique_id or new_device_unique_id()
    if token_variants is None:
        token_variants = [
            "",
            "0" * 64,
            "init",
            "new",
            secrets.token_urlsafe(48),
        ]
    out: list[CreateProbeResult] = []
    async with aiohttp.ClientSession() as http:
        for tok in token_variants:
            sess = AccountSession(
                login_id="",
                token=tok,
                device_unique_id=device_unique_id,
                d9_val=d9_val,
                http=http,
            )
            try:
                await sess.call("GetSystemInfo", {"client_type": 2})
            except PspApiError:
                pass
            try:
                res = await sess.call("login.Authorize", {
                    "login_id": "",
                    "token": tok,
                    "device_unique_id": device_unique_id,
                }, raise_on_error=False)
                raw = res if isinstance(res, dict) else {}
                sk = raw.get("session_key")
                # サーバーから新規 login_id が付与された session_key は "XXX-YYY-ZZZ..." 形式
                ok = bool(sk) and "-" in str(sk)
                login_id = None
                if ok:
                    # session_key は "{login_id}{noise}" の形で返る
                    parts = str(sk).split()
                    for cand in [sk, parts[0]]:
                        import re
                        m = re.match(r"^(\d{3}-\d{3}-\d{3})", cand)
                        if m:
                            login_id = m.group(1)
                            break
                out.append(CreateProbeResult(
                    command=f"login.Authorize(token={tok[:8]!r})",
                    status_code=200 if ok else 0,
                    ok=ok,
                    login_id=login_id,
                    token=tok if ok else None,
                    raw=raw if ok else None,
                ))
                if ok:
                    break
            except PspApiError as e:
                out.append(CreateProbeResult(
                    command=f"login.Authorize(token={tok[:8]!r})",
                    status_code=e.status_code,
                    ok=False,
                    error=f"cd={e.error_cd} msg={e.msg!r}",
                ))
    return out


async def probe_create_commands(d9_val: str | None = None,
                                device_unique_id: str | None = None) -> list[CreateProbeResult]:
    """【診断用・旧探査】 候補 command_name を順に叩く再探査用。
    発行 API は login.Signup で特定済み。通常は使わない。

    注意:
    - 失敗応答でも KONAMI サーバー側にログが残る
    - 本気で量産目的ではなく、API 仕様再確認のための **試行** 用
    """
    import d9val as _d9
    d9_val = d9_val or _d9.resolve_d9_val()
    device_unique_id = device_unique_id or new_device_unique_id()
    out: list[CreateProbeResult] = []

    async with aiohttp.ClientSession() as http:
        sess = AccountSession(
            login_id="",
            token="",
            device_unique_id=device_unique_id,
            d9_val=d9_val,
            http=http,
        )

        # まず GetSystemInfo を叩いて正常系を確認
        try:
            await sess.call("GetSystemInfo", {"client_type": 2})
        except PspApiError as e:
            log.warning("probe: GetSystemInfo failed %s", e)

        for cmd, params_template in CANDIDATE_CREATE_COMMANDS:
            params = dict(params_template)
            if "device_unique_id" in params and params["device_unique_id"] is None:
                params["device_unique_id"] = device_unique_id
            try:
                res = await sess.call(cmd, params, raise_on_error=False)
                # raise_on_error=False でも result が入っていれば成功系の可能性
                raw = res if isinstance(res, dict) else {}
                login_id = raw.get("login_id") or raw.get("user_id") or raw.get("psa_userid")
                token = raw.get("token") or raw.get("auth_token") or raw.get("session_key")
                ok = bool(login_id and token)
                out.append(CreateProbeResult(
                    command=cmd,
                    status_code=200 if ok else 0,
                    ok=ok,
                    login_id=login_id,
                    token=token,
                    raw=raw if ok else None,
                ))
                if ok:
                    log.info("probe HIT: %s -> login_id=%s", cmd, login_id)
                    break
            except PspApiError as e:
                out.append(CreateProbeResult(
                    command=cmd,
                    status_code=e.status_code,
                    ok=False,
                    error=f"cd={e.error_cd} msg={e.msg!r}",
                ))
            except Exception as e:
                out.append(CreateProbeResult(
                    command=cmd,
                    status_code=0,
                    ok=False,
                    error=repr(e),
                ))
    return out
