"""料金の動的設定 — コードを触らずに値段を変えられるようにする。

これまでは bot.py の PRICE_PER_RANK=250 / PRICE_PER_10_LAPS=550 が
ハードコードで、値段を変えるにはコード編集 + 再デプロイが必要だった。

仕組み:
- 料金は live_config.json の "prices" セクションに保存される
- Discord の /料金変更 (管理者) でその場で変更でき、再起動不要で
  料金計算に即反映される。パネルの表示は /販売パネル を設置し直すと
  新しい金額で出る (Discord の仕様で、投稿済みメッセージのボタン
  ラベルは後から変えられないため)
- 拡張カタログ (extensions/catalog.py) の商品も、キー単位で
  上書きできる (product_price)

環境変数 PSP_PRICE_RANK / PSP_PRICE_PER_10 があれば最優先。
"""
from __future__ import annotations

import os
from typing import Any

import live_config

SECTION = "prices"

#: 既定料金 (円) — 従来のハードコード値と同一
DEFAULT_RANK = 250          # ★1〜★8 各1回 日本一
DEFAULT_PER_10_LAPS = 550   # ★M 10周ごと


def _env_int(name: str) -> int | None:
    v = os.environ.get(name)
    if v and v.isdigit() and int(v) >= 0:
        return int(v)
    return None


def _stored() -> dict[str, Any]:
    return live_config.get_section(SECTION)


def price_rank() -> int:
    # 0円 (無料) も正当な設定値なので、falsy 判定ではなく None 判定で見る
    env = _env_int("PSP_PRICE_RANK")
    if env is not None:
        return env
    v = _stored().get("rank")
    return int(v) if v is not None else DEFAULT_RANK


def price_per_10_laps() -> int:
    env = _env_int("PSP_PRICE_PER_10")
    if env is not None:
        return env
    v = _stored().get("per_10_laps")
    return int(v) if v is not None else DEFAULT_PER_10_LAPS


def price_for_laps(laps: int) -> int:
    """★M の周回料金 (10周単位で切り上げ)。"""
    return ((int(laps) + 9) // 10) * price_per_10_laps()


def product_price(key: str, default: int) -> int:
    """拡張カタログ商品の実効価格 (キー単位の上書きがあればそれを優先)。"""
    overrides = _stored().get("products") or {}
    v = overrides.get(key)
    return int(v) if isinstance(v, int) and v >= 0 else int(default)


def set_main_prices(*, rank: int | None = None,
                    per_10_laps: int | None = None) -> dict[str, int]:
    """本体料金を変更する。変更後の全料金を返す。"""
    values: dict[str, Any] = {}
    if rank is not None:
        if rank < 0:
            raise ValueError("rank は 0 以上 (0円=無料も可)")
        values["rank"] = int(rank)
    if per_10_laps is not None:
        if per_10_laps < 0:
            raise ValueError("per_10_laps は 0 以上 (0円=無料も可)")
        values["per_10_laps"] = int(per_10_laps)
    if values:
        live_config.set_values(SECTION, values)
    return summary()


def set_product_price(key: str, price: int) -> None:
    if price < 0:
        raise ValueError("price は 0 以上 (0円=無料も可)")
    overrides = dict(_stored().get("products") or {})
    overrides[key] = int(price)
    live_config.set_values(SECTION, {"products": overrides})


def summary() -> dict[str, int]:
    return {"rank": price_rank(), "per_10_laps": price_per_10_laps()}
