"""フィードサーバ — d9-val 等を HTTP POST で受けて live_config に反映する。

vroad_runner のコメントにあった「feed で更新された値を取り直す」仕組みの
受け口。外部のキャプチャ端末 (スマホ側スクリプト等) から値を送る用。

使い方:
    PSP_FEED_SECRET=<共有シークレット> python tools/feed_server.py [--port 8765]

送信例:
    POST /feed
    X-Feed-Secret: <共有シークレット>
    Content-Type: application/json
    {"login_id": "123-456-789", "d9_val": "...", "app_version": "23.1.0", "app_key": "..."}

    GET /health → {"ok": true, ...live_config の要約}

Bot 本体と同じ PC で動かすこと (data/live_config.json を共有する)。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import live_config  # noqa: E402


class Handler(BaseHTTPRequestHandler):
    secret = os.environ.get("PSP_FEED_SECRET", "")

    def log_message(self, fmt, *args):  # 静かにする
        sys.stderr.write("[feed_server] " + fmt % args + "\n")

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._json(200, {"ok": True, **live_config.status_summary()})
        else:
            self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        if self.path != "/feed":
            self._json(404, {"ok": False, "error": "not found"})
            return
        if self.secret and self.headers.get("X-Feed-Secret") != self.secret:
            self._json(403, {"ok": False, "error": "bad secret"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception as e:
            self._json(400, {"ok": False, "error": f"bad json: {e}"})
            return
        applied = []
        login_id = data.get("login_id") or None
        if data.get("d9_val"):
            live_config.set_d9_val(str(data["d9_val"]), login_id=login_id,
                                   source="feed_server")
            applied.append("d9_val")
        if data.get("app_version") or data.get("app_key"):
            live_config.set_app(app_version=data.get("app_version"),
                                app_key=data.get("app_key"),
                                source="feed_server")
            applied.append("app")
        if data.get("token") and login_id:
            # token のローテーション通知 (保存は storage 側の責務なので記録のみ)
            applied.append("token-noted")
        self._json(200, {"ok": True, "applied": applied})


def main() -> None:
    ap = argparse.ArgumentParser(description="d9-val フィードサーバ")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    if not os.environ.get("PSP_FEED_SECRET"):
        print("⚠ PSP_FEED_SECRET 未設定: 認証なしで待ち受けます (localhost 推奨)")
    srv = HTTPServer((args.host, args.port), Handler)
    print(f"feed_server listening on {args.host}:{args.port}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
