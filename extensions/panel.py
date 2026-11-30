"""プロスピA 拡張代行サービス — 販売パネル UI (Vロード本体とは独立)

既存の SalesPanel (Vロード専用) とは別の View。
商品カテゴリごとに Select Menu を分けて表示する。
"""
from __future__ import annotations

import discord

from .catalog import PRODUCTS, by_category, find, Product


def effective_price(p: Product) -> int:
    """商品の実効価格 (/料金変更 のキー単位上書きがあればそちら)。"""
    try:
        import prices
        return prices.product_price(p.key, p.price)
    except Exception:
        return p.price


CATEGORY_LABELS = {
    "ordeal": "⚔ 試練",
    "cs":     "🏆 チャンピオンシップ",
    "rtb":    "⚽ RTB (リアルタイム対戦)",
    "reward": "🎁 累計報酬自動受領",
    "event":  "🎪 イベント周回",
    "train":  "📈 育成・強化",
    "util":   "📅 ユーティリティ",
}


class CategorySelect(discord.ui.Select):
    def __init__(self, category: str):
        products = by_category(category)
        options = []
        for p in products:
            status = "" if p.impl else " [準備中]"
            options.append(discord.SelectOption(
                label=f"{p.label} ({effective_price(p):,}円){status}",
                value=p.key, emoji=p.emoji,
            ))
        super().__init__(
            placeholder=f"{CATEGORY_LABELS.get(category, category)} — 商品を選ぶ…",
            min_values=1, max_values=1, options=options,
            custom_id=f"ext_select_{category}",
        )
        self.category = category

    async def callback(self, interaction: discord.Interaction) -> None:
        key = self.values[0]
        p = find(key)
        if not p:
            await interaction.response.send_message("商品不明", ephemeral=True)
            return
        if key in ("event_yakyuban", "event_scenario"):
            # イベント単体代行は本体の /イベントパネル で販売している
            await interaction.response.send_message(
                f"✅ **{p.label}** は **/イベントパネル** からご依頼ください。\n"
                f"料金: {effective_price(p):,}円",
                ephemeral=True)
            return
        if not p.impl:
            await interaction.response.send_message(
                f"🚧 **{p.label}** は **準備中** です。\n"
                f"優先実装のご要望は運営までお問い合わせください。",
                ephemeral=True)
            return
        # 本実装時はここでカテゴリごとの Modal を呼ぶ
        await interaction.response.send_message(
            f"✅ `{p.key}` の処理フローはカテゴリ `{p.category}` のハンドラ実装待ち。",
            ephemeral=True)


class ExtendedSalesPanel(discord.ui.View):
    """拡張代行サービスの販売パネル (永続)。

    View は components 5 行上限なので 1 パネル = 5 Select Menu まで。
    7 カテゴリあるので 2 パネルに分割する想定だが、現状 1 枚目に 5 件並べる。
    """

    def __init__(self):
        super().__init__(timeout=None)
        for cat in list(CATEGORY_LABELS.keys())[:5]:
            self.add_item(CategorySelect(cat))


class ExtendedSalesPanel2(discord.ui.View):
    """拡張代行サービス - 2 枚目 (残りカテゴリ)。"""

    def __init__(self):
        super().__init__(timeout=None)
        for cat in list(CATEGORY_LABELS.keys())[5:]:
            self.add_item(CategorySelect(cat))
