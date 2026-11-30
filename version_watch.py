"""バージョン追従の自動化 — ストア監視 + サーバ兆候検知 + 自動適用。

これまでは config.py の app_version = "23.0.0" を手で書き換える運用で、
アプリが更新されると Bot が止まるまで気付けなかった。
(実際、2026-11-24 に Ver.23.1.0 が出た時点でも Bot 側は 23.0.0 のままだった)

追従の仕組みは 3 層:

  1. ストア監視 (定期): App Store (iTunes Lookup API) と Google Play の
     公開ページから最新版を取得し、現在の実効バージョンと比較。
     新版があれば live_config の app_version 上書きへ自動適用する
     (PSP_AUTO_VERSION_UPDATE=0 で無効化可)。app_key はストアからは
     取れないので据え置きにし、「app_key 要確認」フラグを立てる。
     app_key が変わっていた場合は下記 2/3 の経路で新しい値が入る。
  2. キャプチャ追従: tools/mitm_feed.py / d9val.py import が実機の
     d9-app-version / d9-app-key を拾うと live_config 経由で即反映。
  3. サーバ兆候検知: API エラー文にバージョン起因らしい文言が含まれて
     いたら psp_client が check() を即時実行して 1 回だけ再ログインを試す。
     GetSystemInfo のレスポンスにバージョン系キーがあれば記録する。

CLI:
  python version_watch.py            # 現在値 vs ストア最新を表示
  python version_watch.py --apply    # 自動適用も行う
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import time
import urllib.request
from typing import Any

import live_config

log = logging.getLogger(__name__)

PACKAGE_ID = "jp.konami.prospia"
ITUNES_LOOKUP_URL = f"https://itunes.apple.com/lookup?bundleId={PACKAGE_ID}&country=jp"
PLAY_URL = f"https://play.google.com/store/apps/details?id={PACKAGE_ID}&hl=ja&gl=JP"
CHECK_INTERVAL_SEC = 6 * 3600

_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_VERSION_ERROR_PATTERNS = (
    "バージョン", "アップデートしてください", "アップデートが必要",
    "version", "update required", "please update", "app_version",
    "強制アップデート", "最新バージョン",
)


def parse_version(v: str | None) -> tuple[int, int, int] | None:
    if not v:
        return None
    m = _VERSION_RE.match(str(v).strip())
    return tuple(int(x) for x in m.groups()) if m else None


def is_newer(candidate: str | None, current: str | None) -> bool:
    c, cur = parse_version(candidate), parse_version(current)
    if c is None or cur is None:
        return bool(candidate) and candidate != current
    return c > cur


def auto_apply_enabled() -> bool:
    return os.environ.get("PSP_AUTO_VERSION_UPDATE", "1") != "0"


def _http_get(url: str, timeout: float = 20.0) -> bytes:
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_itunes_version() -> dict[str, Any] | None:
    """App Store は公式 Lookup API で正確な version が取れる (本命)。"""
    try:
        data = json.loads(_http_get(ITUNES_LOOKUP_URL).decode("utf-8"))
        results = data.get("results") or []
        if not results:
            return None
        r0 = results[0]
        if not parse_version(r0.get("version")):
            return None
        return {"version": r0["version"], "source": "app-store",
                "released_at": r0.get("currentVersionReleaseDate"),
                "notes": (r0.get("releaseNotes") or "")[:200]}
    except Exception as e:
        log.warning("itunes lookup failed: %s", e)
        return None


def fetch_play_version() -> dict[str, Any] | None:
    """Google Play は公開ページの「Ver.X.Y.Z」表記から取る (予備)。"""
    try:
        html = _http_get(PLAY_URL).decode("utf-8", errors="replace")
    except Exception as e:
        log.warning("play fetch failed: %s", e)
        return None
    m = re.search(r"【Ver\.(\d+\.\d+\.\d+)】", html)
    if not m:
        m = re.search(r'"(\d+\.\d+\.\d+)"', html)
    if not m:
        return None
    return {"version": m.group(1), "source": "google-play"}


def fetch_store_version() -> dict[str, Any] | None:
    """両ストアを見て、より新しい方を採用する。"""
    cands = [c for c in (fetch_itunes_version(), fetch_play_version()) if c]
    if not cands:
        return None
    cands.sort(key=lambda c: parse_version(c["version"]) or (0, 0, 0))
    return cands[-1]


def current_version() -> str:
    """現在の実効 app_version (live_config / env 込み)。循環 import 回避に遅延 import。"""
    from config import APP
    return APP.app_version


def check(apply: bool | None = None) -> dict[str, Any]:
    """ストア最新版と比較し、必要なら自動適用する。

    戻り値: {current, latest, source, update_available, applied,
             app_key_may_be_stale, checked_at, error?}
    """
    if apply is None:
        apply = auto_apply_enabled()
    cur = current_version()
    store = fetch_store_version()
    out: dict[str, Any] = {"current": cur, "latest": None, "source": None,
                           "update_available": False, "applied": False,
                           "app_key_may_be_stale": False,
                           "checked_at": time.time()}
    if store is None:
        out["error"] = "store fetch failed (両ストアとも取得不可)"
        return out
    out["latest"] = store["version"]
    out["source"] = store["source"]
    out["update_available"] = is_newer(store["version"], cur)
    live_config.set_store_info({
        "latest_version": store["version"], "source": store["source"],
        "checked_at": out["checked_at"], "released_at": store.get("released_at"),
    })
    if out["update_available"]:
        log.warning("new app version detected: %s -> %s (via %s)",
                    cur, store["version"], store["source"])
        out["app_key_may_be_stale"] = True
        if apply:
            live_config.set_app(app_version=store["version"],
                                source=f"store-auto:{store['source']}")
            out["applied"] = True
            out["current"] = store["version"]
            log.warning("app_version auto-applied: %s (app_key は据え置き。"
                        "変わっている場合は mitm フィード / d9val import で更新)",
                        store["version"])
    return out


def is_version_error(status_code: int, msg: str | None) -> bool:
    """API エラーがバージョン起因っぽいか。"""
    text = (msg or "").lower()
    return any(p.lower() in text for p in _VERSION_ERROR_PATTERNS)


_hint_warned: set[str] = set()


def note_server_version_hint(result: Any) -> str | None:
    """GetSystemInfo 等のレスポンスにバージョン系キーがあれば拾って記録する。

    サーバーは platform_check_version のような「チェック専用」の版を返す
    ことがあり (例: 実ストア最新 23.1.0 に対して 23.2.1)、これは
    ストア未公開の版なので自動適用はしない。ヒントとして別枠に記録し、
    警告ログは同一バージョンにつきプロセス内で 1 回だけ出す
    (以前はログインのたびに警告し、ストア確認の記録まで上書きしていた)。
    """
    if not isinstance(result, dict):
        return None
    candidates: list[str] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                lk = str(k).lower()
                if any(t in lk for t in ("version", "app_ver")) and isinstance(v, str):
                    if parse_version(v):
                        candidates.append(v)
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    walk(result)
    if not candidates:
        return None
    found = max(candidates, key=lambda v: parse_version(v) or ())
    if found and is_newer(found, current_version()):
        if found not in _hint_warned:
            _hint_warned.add(found)
            log.warning("server hinted newer version: %s (current %s) "
                        "— ストア未公開の可能性があるため自動適用しません",
                        found, current_version())
        live_config.set_values("store_hint", {
            "version": found, "checked_at": time.time(),
        })
    return found


def main() -> None:
    ap = argparse.ArgumentParser(description="プロスピA バージョン追従チェック")
    ap.add_argument("--apply", action="store_true", help="新版があれば自動適用する")
    args = ap.parse_args()
    r = check(apply=args.apply or None)
    print(json.dumps(r, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
