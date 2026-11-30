"""周回設定の動的変更 — ペースと並列数を Discord から変える。

これまでは config.py の RunnerConfig (環境変数 PSP_*) でしか変えられず、
変更には再デプロイ/再起動が必要だった。

仕組み:
- 設定は live_config.json の "pacing" セクションに保存される
- /周回設定 (管理者) で変更すると、その場で RUNNER (config の単一
  インスタンス) の属性を書き換える。ランナーは待機のたびに RUNNER の
  属性を読むので、稼働中の代行にも次の待機から即反映され、再起動不要
- 並列数 (石垢ファームの同時実行数) も同じセクションに保存され、
  bot 側のファーム用セマフォに反映される
- 起動時に apply_saved() で保存値を RUNNER へ反映する
  (初期値は config の既定値 + PSP_* 環境変数)
"""
from __future__ import annotations

import os
from typing import Any

import live_config
from config import RUNNER

SECTION = "pacing"

#: 秒数フィールド (min/max ペア)
_SEC_PAIRS = (("match_dur_min", "match_dur_max"),
              ("inter_match_min", "inter_match_max"),
              ("long_break_min", "long_break_max"),
              ("min_rpc_gap", "max_rpc_gap"))
_SEC_MAX = 3600.0

#: 並列数 (石垢ファームの同時実行数) の既定値と範囲
PARALLEL_DEFAULT = 3
PARALLEL_MIN = 1
PARALLEL_MAX = 100
_parallel_current: int | None = None


def get_parallel() -> int:
    """現在の並列数。保存値 > 環境変数 PSP_PARALLEL > 既定 3。"""
    global _parallel_current
    if _parallel_current is None:
        v: Any = live_config.get_section(SECTION).get("parallel")
        if v is None:
            v = os.environ.get("PSP_PARALLEL")
        try:
            iv = int(v) if v is not None else PARALLEL_DEFAULT
        except (TypeError, ValueError):
            iv = PARALLEL_DEFAULT
        _parallel_current = iv if PARALLEL_MIN <= iv <= PARALLEL_MAX else PARALLEL_DEFAULT
    return _parallel_current


def current() -> dict[str, Any]:
    """現在の実効ペース (RUNNER の値) と並列数を返す。"""
    return {
        "match_dur_min": RUNNER.match_dur_min,
        "match_dur_max": RUNNER.match_dur_max,
        "inter_match_min": RUNNER.inter_match_min,
        "inter_match_max": RUNNER.inter_match_max,
        "long_break_every": RUNNER.long_break_every,
        "long_break_min": RUNNER.long_break_min,
        "long_break_max": RUNNER.long_break_max,
        "min_rpc_gap": RUNNER.min_rpc_gap,
        "max_rpc_gap": RUNNER.max_rpc_gap,
        "parallel": get_parallel(),
    }


def _check_pairs(vals: dict[str, Any]) -> None:
    for lo, hi in _SEC_PAIRS:
        if vals[lo] > vals[hi]:
            raise ValueError(f"{lo} ({vals[lo]}) が {hi} ({vals[hi]}) より大きい")


def _validate_updates(updates: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, v in updates.items():
        if v is None:
            continue
        if key == "long_break_every":
            iv = int(v)
            if iv < 0 or iv > 10000:
                raise ValueError("長休憩の間隔は 0〜10000 試合 (0=なし)")
            out[key] = iv
        elif key == "parallel":
            iv = int(v)
            if iv < PARALLEL_MIN or iv > PARALLEL_MAX:
                raise ValueError(
                    f"並列数は {PARALLEL_MIN}〜{PARALLEL_MAX} で指定してください")
            out[key] = iv
        elif key in ("match_dur_min", "match_dur_max", "inter_match_min",
                     "inter_match_max", "long_break_min", "long_break_max",
                     "min_rpc_gap", "max_rpc_gap"):
            fv = float(v)
            if fv < 0 or fv > _SEC_MAX:
                raise ValueError("秒数は 0〜3600 で指定してください")
            out[key] = fv
    merged = current()
    merged.update(out)
    _check_pairs(merged)
    return out


def _apply(values: dict[str, Any]) -> None:
    global _parallel_current
    for k, v in values.items():
        if k == "parallel":
            _parallel_current = int(v)
            continue  # RUNNER の属性ではない
        setattr(RUNNER, k, v)


def apply_saved() -> dict[str, Any]:
    """起動時: 保存済みの周回設定を RUNNER と並列数へ反映する。"""
    stored = live_config.get_section(SECTION)
    cand = {k: stored[k] for k in current() if k in stored}
    if cand:
        try:
            _apply(_validate_updates(cand))
        except (ValueError, TypeError):
            pass  # 壊れた保存値は無視して既定+環境変数で動く
    return current()


def set_pacing(**updates: Any) -> dict[str, Any]:
    """周回設定を変更する。変更後の実効値を返す。"""
    out = _validate_updates(updates)
    if out:
        live_config.set_values(SECTION, out)
        _apply(out)
    return current()


def summary_text() -> str:
    c = current()
    brk = ("なし" if c["long_break_every"] == 0 else
           f"{c['long_break_every']}試合ごとに {c['long_break_min']:g}〜{c['long_break_max']:g}秒")
    return (f"試合時間: {c['match_dur_min']:g}〜{c['match_dur_max']:g}秒\n"
            f"試合間: {c['inter_match_min']:g}〜{c['inter_match_max']:g}秒\n"
            f"長休憩: {brk}\n"
            f"API間隔: {c['min_rpc_gap']:g}〜{c['max_rpc_gap']:g}秒\n"
            f"並列数: {c['parallel']} (石垢の同時周回数)")
