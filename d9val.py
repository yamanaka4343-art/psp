"""d9-val の動的更新 — 解決・鮮度管理・キャプチャ取り込み。

d9-val は GameGuard 由来の値で、実機アプリを起動するたびに変わり得る。
これまでは Account.d9_val に固定保存して流用するしかなく、値が古くなると
全リクエストが弾かれる「ある日突然動かなくなる」状態になっていた。

このモジュールで 3 つの更新経路を用意し、psp_client がリクエスト毎に
最新値を解決するようにした (Bot 本体の再起動は不要):

  1. mitm フィード     … tools/mitm_feed.py (mitmproxy) が実機通信から
                          d9-val / app-key / app-version を自動で拾って
                          live_config に書き込む (常時運用の本命)
  2. フィードサーバ    … tools/feed_server.py へ POST して更新
  3. キャプチャ取込    … 既存の capture_psp.jsonl や HAR を本モジュールの
                          CLI で取り込む (ワンショット更新)
  4. 手動              … Discord の /d9val更新、または本モジュールの CLI

解決順位 (resolve_d9_val):
  環境変数 PSP_D9_VAL > live_config のアカウント別 > live_config の全体用
  > アカウント保存値 (storage) > 既定値

CLI:
  python d9val.py status
  python d9val.py set <value> [--login-id 123-456-789]
  python d9val.py import <capture_psp.jsonl | capture.har>
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from pathlib import Path
from typing import Any, Iterable

import live_config

log = logging.getLogger(__name__)

#: GameGuard 未初期化時に実機が送っていた値 (未ログイン系での既定)
UNINITIALIZED_D9_VAL = "error:empty uc."
#: 鮮度の目安。これを超えたら「古いかもしれない」と警告する (24h)
STALE_AFTER_SEC = 24 * 3600


def resolve_d9_val(login_id: str | None = None, stored: str | None = None,
                   default: str = UNINITIALIZED_D9_VAL) -> str:
    """その時点で最も新しい d9_val を返す。"""
    v = live_config.get_d9_val(login_id)
    if v and live_config.is_usable_d9_val(v):
        return v
    if stored:
        return stored
    return default


def is_stale(login_id: str | None = None) -> bool:
    age = live_config.d9_age_seconds(login_id)
    return age is None or age > STALE_AFTER_SEC


def note_response_d9_val(value: str | None, login_id: str | None = None) -> bool:
    """API レスポンスヘッダに新しい d9-val が乗ってきたら取り込む。

    GameGuard がセッション中に値をローテーションした場合の追従用。
    変わっていたら True。
    """
    if not live_config.is_usable_d9_val(value):
        return False
    cur = live_config.get_d9_val(login_id)
    if cur == value:
        return False
    live_config.set_d9_val(value, login_id=login_id, source="response-header")
    log.info("d9-val rotated via response header (login_id=%s)", login_id or "-")
    return True


# ---------------------------------------------------------------------------
# キャプチャ取り込み
# ---------------------------------------------------------------------------

def _header_get(headers: Any, name: str) -> str | None:
    """dict / [ {name,value} ] / [ [k,v] ] のどの形式でもヘッダを引く。"""
    if not headers:
        return None
    lname = name.lower()
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == lname:
                return str(v)
        return None
    if isinstance(headers, list):
        for item in headers:
            if isinstance(item, dict):
                if str(item.get("name", "")).lower() == lname:
                    return str(item.get("value", ""))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                if str(item[0]).lower() == lname:
                    return str(item[1])
    return None


def extract_from_headers(headers: Any) -> dict[str, str] | None:
    """KONAMI 向けリクエストヘッダ群から追従対象の値を抜く。"""
    d9 = _header_get(headers, "d9-val")
    if not live_config.is_usable_d9_val(d9):
        return None
    out = {"d9_val": d9}
    for key, hdr in (("app_key", "d9-app-key"),
                     ("app_version", "d9-app-version"),
                     ("login_id", "psa-userid"),
                     ("device_unique_id", "device_unique_id"),
                     ("user_agent", "User-Agent")):
        v = _header_get(headers, hdr)
        if v:
            out[key] = v
    return out


def _iter_capture_records(path: Path) -> Iterable[dict[str, Any]]:
    """capture_psp.jsonl (1行1JSON) / HAR の両形式をレコード列にする。"""
    text = path.read_text("utf-8", errors="replace")
    if path.suffix.lower() == ".har" or text.lstrip().startswith('{"log"'):
        har = json.loads(text)
        for entry in (har.get("log", {}).get("entries") or []):
            yield entry.get("request") or {}
        return
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            # mitmproxy / 自前キャプチャの揺れを吸収: request 直下 or トップ直下
            yield obj.get("request") or obj


def import_capture(path: str | Path, *, apply: bool = True) -> dict[str, Any]:
    """キャプチャファイルから最新の d9-val / app-key / app-version を取り込む。

    戻り値: {records, hits, latest: {...}, applied: bool}
    """
    path = Path(path)
    records = 0
    latest: dict[str, str] | None = None
    latest_by_login: dict[str, dict[str, str]] = {}
    for rec in _iter_capture_records(path):
        records += 1
        headers = rec.get("headers") if isinstance(rec, dict) else None
        found = extract_from_headers(headers)
        if not found:
            continue
        latest = found  # ファイル順 = 時系列前提で最後勝ち
        lid = found.get("login_id")
        if lid and lid != "null":
            latest_by_login[lid] = found

    result: dict[str, Any] = {"records": records, "latest": latest,
                              "accounts": sorted(latest_by_login), "applied": False}
    if apply and latest:
        live_config.set_d9_val(latest["d9_val"], source=f"capture:{path.name}")
        for lid, f in latest_by_login.items():
            live_config.set_d9_val(f["d9_val"], login_id=lid,
                                   source=f"capture:{path.name}")
        if latest.get("app_version") or latest.get("app_key"):
            live_config.set_app(app_version=latest.get("app_version"),
                                app_key=latest.get("app_key"),
                                source=f"capture:{path.name}")
        result["applied"] = True
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _fmt_age(sec: float | None) -> str:
    if sec is None:
        return "未取得"
    if sec < 3600:
        return f"{int(sec // 60)}分前"
    if sec < 86400:
        return f"{sec / 3600:.1f}時間前"
    return f"{sec / 86400:.1f}日前"


def main() -> None:
    ap = argparse.ArgumentParser(description="d9-val 動的更新ユーティリティ")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p_set = sub.add_parser("set")
    p_set.add_argument("value")
    p_set.add_argument("--login-id", default=None)
    p_imp = sub.add_parser("import")
    p_imp.add_argument("file")
    p_imp.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.cmd == "status":
        ent = live_config.get_d9_entry()
        print(f"d9-val (全体): {'設定済 (先頭4文字 ' + ent['value'][:4] + '…)' if ent else '未設定'}")
        print(f"最終更新: {_fmt_age(live_config.d9_age_seconds())}  source={ent.get('source') if ent else '-'}")
        print(f"鮮度: {'⚠ 古い可能性あり (24h超 or 未取得)' if is_stale() else 'OK'}")
        s = live_config.status_summary()
        print(f"アカウント別 d9-val: {s['d9_accounts']} 件")
    elif args.cmd == "set":
        live_config.set_d9_val(args.value, login_id=args.login_id, source="d9val-cli")
        print("更新しました (Bot 再起動不要で次のリクエストから反映)")
    elif args.cmd == "import":
        r = import_capture(args.file, apply=not args.dry_run)
        print(json.dumps(r, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
