"""プロスピA 拡張代行サービス — 商品カタログ (Vロード本体とは独立)

既存の Vロード Bot システム (bot.py / vroad_runner.py / account_creator.py 等)
とは **別システム**として扱う。将来統合することも可能だが、現状は分離。

- 価格は各商品ごとに個別設定
- impl=True のみ Bot が即処理、impl=False は「準備中」扱い
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Product:
    key: str
    emoji: str
    label: str
    price: int
    category: str          # "ordeal" / "cs" / "rtb" / "reward" / "event" / etc
    impl: bool = False     # 本実装済みなら True


PRODUCTS: list[Product] = [
    # 試練
    Product("ordeal_1",     "⚔", "試練 1 クリア",                    400,   "ordeal"),
    Product("ordeal_all",   "🗡", "試練 全ステージ制覇",              3000,  "ordeal"),
    # チャンピオンシップ
    Product("cs_entry",     "🏅", "CS 予選通過",                     2500,  "cs"),
    Product("cs_best16",    "🏆", "CS ベスト16到達",                 5000,  "cs"),
    Product("cs_best8",     "🥇", "CS ベスト8到達",                  10000, "cs"),
    # リアルタイム対戦
    Product("rtb_rank_up",  "⚽", "RTB ランク昇格 (1ランク)",        1500,  "rtb"),
    Product("rtb_rank_up5", "⚾", "RTB ランク昇格 (5ランク)",        6000,  "rtb"),
    # 累計報酬自動受領
    Product("reward_week",  "🎁", "累計報酬 自動受領 (1週間)",       300,   "reward"),
    Product("reward_month", "🎀", "累計報酬 自動受領 (月額)",        550,   "reward"),
    # イベント周回
    Product("event_hrderby","🎯", "ホームランダービー 周回パック",    800,   "event"),
    Product("event_festa",  "🎪", "フェスタ 周回パック",              800,   "event"),
    Product("event_tower",  "🗼", "タワー 攻略 (最上階まで)",         2500,  "event"),
    Product("event_labyri", "🧩", "ラビリンス 完走",                 1500,  "event"),
    Product("event_pack7",  "🎮", "イベント周回パック (7日 任意イベント)", 2000, "event"),
    # イベント単体代行 (本体の /イベントパネル で販売・実装済み)
    Product("event_yakyuban","⚾", "野球盤 全クリ",                   200,   "event", impl=True),
    Product("event_scenario","📖", "シナリオ 全クリ",                 300,   "event", impl=True),
    # 育成・強化系
    Product("train_sakusuto","📈", "サクセスストーリー 1 周",         700,   "train"),
    Product("train_lvup",   "⭐", "プレイヤーLv +10",                  400,   "train"),
    # ユーティリティ
    Product("util_login",   "📅", "毎日ログイン代行 (月額)",          300,   "util"),
    Product("util_gacha",   "🎲", "無料ガチャ自動実行 (月額)",        400,   "util"),
]


def by_category(cat: str) -> list[Product]:
    return [p for p in PRODUCTS if p.category == cat]


def find(key: str) -> Product | None:
    for p in PRODUCTS:
        if p.key == key:
            return p
    return None
