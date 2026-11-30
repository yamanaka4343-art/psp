"""動的設定ストア — 再起動なしで差し替わる値を 1 ファイルに集約する。

対象は次の 3 種類。これらは全て「実機のアップデートや GameGuard の
ローテーションで変わる」値で、コードに固定すると Bot が止まる原因になる。

  1. app_version / app_key   … バージョン追従 (version_watch.py が更新)
  2. d9_val                  … GameGuard 由来。全体用 + アカウント別
                               (tools/mitm_feed.py / tools/feed_server.py /
                                d9val.py のキャプチャ取り込みが更新)
  3. store の最新版情報      … version_watch のチェック結果の記録

保存先: data/live_config.json (環境変数 PSP_LIVE_CONFIG_PATH で変更可)
書き込みは tmp ファイル経由の原子的置換。読み込みは mtime でキャッシュし、
別プロセス (mitm フィード等) が更新したら次の読みで自動的に反映される。

環境変数が最優先 (PSP_APP_VERSION / PSP_APP_KEY / PSP_D9_VAL)。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()  # _update -> load の再入があるため RLock 必須
_cache: dict[str, Any] = {}
_cache_mtime: float = -1.0
_cache_path: Path | None = None


def config_path() -> Path:
    p = os.environ.get("PSP_LIVE_CONFIG_PATH")
    if p:
        return Path(p)
    return Path(__file__).resolve().parent / "data" / "live_config.json"


def _empty() -> dict[str, Any]:
    return {"app": {}, "d9": {"accounts": {}}, "store": {}}


def load() -> dict[str, Any]:
    """live_config.json を読む。別プロセスが更新していたら再読込する。"""
    global _cache, _cache_mtime, _cache_path
    path = config_path()
    with _LOCK:
        if _cache_path != path:
            _cache, _cache_mtime, _cache_path = {}, -1.0, path
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return _cache or _empty()
        if mtime != _cache_mtime:
            try:
                data = json.loads(path.read_text("utf-8"))
                if isinstance(data, dict):
                    data.setdefault("app", {})
                    data.setdefault("d9", {}).setdefault("accounts", {})
                    data.setdefault("store", {})
                    _cache = data
                    _cache_mtime = mtime
            except (OSError, json.JSONDecodeError):
                pass
        return _cache or _empty()


def _save(data: dict[str, Any]) -> None:
    global _cache, _cache_mtime, _cache_path
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(path)
    with _LOCK:
        _cache, _cache_path = data, path
        try:
            _cache_mtime = path.stat().st_mtime
        except OSError:
            _cache_mtime = -1.0


def _update(mutator) -> dict[str, Any]:
    with _LOCK:
        data = json.loads(json.dumps(load()))  # ディープコピー
        mutator(data)
        _save(data)
        return data


# ---------------------------------------------------------------------------
# app_version / app_key
# ---------------------------------------------------------------------------

def get_app_version(default: str) -> str:
    v = os.environ.get("PSP_APP_VERSION")
    if v:
        return v
    return load().get("app", {}).get("app_version") or default


def get_app_key(default: str) -> str:
    v = os.environ.get("PSP_APP_KEY")
    if v:
        return v
    return load().get("app", {}).get("app_key") or default


def set_app(*, app_version: str | None = None, app_key: str | None = None,
            source: str = "") -> None:
    """app_version / app_key を更新。前の値は previous_* に残し巻き戻せるようにする。"""
    def mut(d: dict[str, Any]) -> None:
        app = d.setdefault("app", {})
        if app_version and app_version != app.get("app_version"):
            app["previous_app_version"] = app.get("app_version")
            app["app_version"] = app_version
        if app_key and app_key != app.get("app_key"):
            app["previous_app_key"] = app.get("app_key")
            app["app_key"] = app_key
        app["updated_at"] = time.time()
        app["source"] = source
    _update(mut)


def rollback_app_version() -> str | None:
    """直前の app_version に巻き戻す。巻き戻せたらその値を返す。"""
    prev = load().get("app", {}).get("previous_app_version")
    if not prev:
        return None
    def mut(d: dict[str, Any]) -> None:
        app = d.setdefault("app", {})
        app["app_version"], app["previous_app_version"] = prev, app.get("app_version")
        app["updated_at"] = time.time()
        app["source"] = "rollback"
    _update(mut)
    return prev


# ---------------------------------------------------------------------------
# d9_val
# ---------------------------------------------------------------------------

def get_d9_val(login_id: str | None = None) -> str | None:
    """環境変数 > アカウント別 > 全体用 の順で d9_val を引く。"""
    v = os.environ.get("PSP_D9_VAL")
    if v:
        return v
    d9 = load().get("d9", {})
    if login_id:
        ent = (d9.get("accounts") or {}).get(login_id)
        if ent and ent.get("value"):
            return ent["value"]
    ent = d9.get("global")
    if ent and ent.get("value"):
        return ent["value"]
    return None


def get_d9_entry(login_id: str | None = None) -> dict[str, Any] | None:
    d9 = load().get("d9", {})
    if login_id:
        ent = (d9.get("accounts") or {}).get(login_id)
        if ent:
            return ent
    return d9.get("global")


def is_usable_d9_val(value: str | None) -> bool:
    """d9-val として使える値か。

    GameGuard 未初期化時のセンチネル "error:empty uc." のような
    "error" で始まる値や空白を含む値は、実値ではないので弾く。
    (レスポンスヘッダや未初期化状態のキャプチャから紛れ込むと、
    全アカウントの解決値を上書きしてしまうため)
    """
    if not value:
        return False
    v = value.strip()
    if not v or " " in v:
        return False
    if v.lower().startswith("error"):
        return False
    return True


def set_d9_val(value: str, *, login_id: str | None = None, source: str = "") -> None:
    if not is_usable_d9_val(value):
        return
    def mut(d: dict[str, Any]) -> None:
        d9 = d.setdefault("d9", {})
        ent = {"value": value, "updated_at": time.time(), "source": source}
        if login_id:
            d9.setdefault("accounts", {})[login_id] = ent
        else:
            d9["global"] = ent
    _update(mut)


def d9_age_seconds(login_id: str | None = None) -> float | None:
    ent = get_d9_entry(login_id)
    if not ent or not ent.get("updated_at"):
        return None
    return max(0.0, time.time() - float(ent["updated_at"]))


# ---------------------------------------------------------------------------
# 汎用セクション (料金など)
# ---------------------------------------------------------------------------

def get_section(name: str) -> dict[str, Any]:
    return dict(load().get(name, {}) or {})


def set_values(name: str, values: dict[str, Any]) -> None:
    """任意セクションに値をマージ保存する (prices.py 等から使う)。"""
    def mut(d: dict[str, Any]) -> None:
        sec = d.setdefault(name, {})
        sec.update(values)
    _update(mut)


# ---------------------------------------------------------------------------
# store チェック結果
# ---------------------------------------------------------------------------

def set_store_info(info: dict[str, Any]) -> None:
    def mut(d: dict[str, Any]) -> None:
        d["store"] = dict(info)
    _update(mut)


def status_summary() -> dict[str, Any]:
    """管理コマンド / CLI 表示用の要約 (値はマスクする)。"""
    data = load()
    app = data.get("app", {})
    store = data.get("store", {})

    def mask(v: str | None) -> str | None:
        if not v:
            return None
        return v[:4] + "…" if len(v) > 6 else "設定済"

    gent = get_d9_entry()
    return {
        "app_version_override": app.get("app_version"),
        "app_key_override": mask(app.get("app_key")),
        "app_updated_at": app.get("updated_at"),
        "app_source": app.get("source"),
        "d9_global": mask(gent.get("value")) if gent else None,
        "d9_global_age_sec": d9_age_seconds(),
        "d9_accounts": len((data.get("d9", {}).get("accounts") or {})),
        "store_latest": store.get("latest_version"),
        "store_checked_at": store.get("checked_at"),
    }
