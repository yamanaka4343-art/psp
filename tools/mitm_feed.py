"""mitm フィード — 実機のプロスピA通信から変わる値を自動で拾い続ける。

d9-val (GameGuard) / d9-app-key / d9-app-version は実機アプリの通信にしか
現れない。実機を mitmproxy 経由で一度起動するだけで、このアドオンが
ヘッダを拾って data/live_config.json に書き込み、稼働中の Bot は
再起動なしで次のリクエストから新しい値を使う。

使い方 (実機と同じ LAN の PC で):

    pip install mitmproxy
    mitmdump -s tools/mitm_feed.py --listen-port 8080

    → 実機の Wi-Fi プロキシを この PC:8080 に向け、mitm.it で証明書を
      入れてからプロスピAを起動する。以後は起動のたびに自動更新される。

Bot 本体と同じ PC で動かすのが前提 (live_config.json を共有するため)。
別 PC で拾った場合は capture をエクスポートして
`python d9val.py import capture_psp.jsonl` でも取り込める。
"""
from __future__ import annotations

import sys
from pathlib import Path

# Bot 本体モジュール (live_config) を import できるようにする
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import live_config  # noqa: E402

TARGET_HOST = "arb-as.mo.konami.net"


def _h(headers, name: str):
    """mitmproxy の Headers / dict / list どれでも引けるようにする。"""
    try:
        v = headers.get(name)
        if v:
            return v
    except Exception:
        pass
    lname = name.lower()
    try:
        items = headers.items()
    except Exception:
        items = headers if isinstance(headers, (list, tuple)) else []
    for item in items:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            k, v = item
            if str(k).lower() == lname:
                return v.decode() if isinstance(v, bytes) else str(v)
        elif isinstance(item, str) and ":" in item:
            k, v = item.split(":", 1)
            if k.strip().lower() == lname:
                return v.strip()
    return None


def handle_headers(headers, *, source: str = "mitm_feed") -> dict:
    """ヘッダ群から追従対象を live_config に反映。反映内容を返す (テスト用)。"""
    applied: dict[str, str] = {}
    d9 = _h(headers, "d9-val")
    login_id = _h(headers, "psa-userid")
    if d9:
        live_config.set_d9_val(d9, source=source)
        applied["d9_val"] = d9
        if login_id and login_id != "null":
            live_config.set_d9_val(d9, login_id=login_id, source=source)
            applied["login_id"] = login_id
    app_version = _h(headers, "d9-app-version")
    app_key = _h(headers, "d9-app-key")
    if app_version or app_key:
        live_config.set_app(app_version=app_version, app_key=app_key, source=source)
        if app_version:
            applied["app_version"] = app_version
        if app_key:
            applied["app_key"] = app_key
    return applied


class MitmFeed:
    """mitmproxy アドオン本体。"""

    def request(self, flow) -> None:
        try:
            if TARGET_HOST not in (flow.request.pretty_host or ""):
                return
            applied = handle_headers(flow.request.headers)
            if applied:
                print(f"[mitm_feed] updated: {sorted(applied)} "
                      f"(login_id={applied.get('login_id', '-')})")
        except Exception as e:  # フィードの失敗で通信を止めない
            print(f"[mitm_feed] request hook error: {e}")

    def response(self, flow) -> None:
        try:
            if TARGET_HOST not in (flow.request.pretty_host or ""):
                return
            if flow.response is None:
                return
            d9 = _h(flow.response.headers, "d9-val")
            if d9:
                login_id = _h(flow.request.headers, "psa-userid")
                live_config.set_d9_val(
                    d9,
                    login_id=login_id if login_id and login_id != "null" else None,
                    source="mitm_feed:response")
                print("[mitm_feed] d9-val rotated (response header)")
        except Exception as e:
            print(f"[mitm_feed] response hook error: {e}")


addons = [MitmFeed()]
