"""プロスピA Vロード 自動代行 Discord Bot — 販売用最小構成

スラッシュコマンド (管理者のみ):
    /販売パネル     販売パネルを設置
    /新規発行       新規アカウント作成 → 引き継ぎ情報を DM
    /paypayログイン   販売者の PayPay を登録 (パスワード認証 → OTL リンク認証)
    /paypay確認       販売者の PayPay 登録状態を確認
    /paypayログアウト 保存済みの PayPay ログイン情報を削除

顧客は一切スラッシュコマンドを使いません。
販売パネルのボタン → 引き継ぎ入力 → (有料なら) PayPay リンクで入金
→ 自動代行開始 → DM に進捗配信。
停止・状況確認も DM 内のボタンだけで完結します。

PayPay 決済は自販機 Bot (FreeVendingBot) の paypaython 方式:
- 販売者ログインは paypay_client.py (トークンのみ保存、パスワードは保存しない)
- 入金は paypaython の link_check / link_receive で、リンクの状態 (PENDING)・
  金額・パスコードを検証してから受け取る。料金 0 円の商品は決済をスキップする
"""
from __future__ import annotations

import asyncio
import io
import logging
import logging.handlers
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import LOG_FILE, env, load_env
from storage import Account, AccountStore
from vroad_runner import VroadRunner, VroadStatus
import prices as _prices
import pacing as _pacing

load_env()

TOKEN = env("DISCORD_TOKEN")
DISCORD_GUILD_ID = int(env("DISCORD_GUILD_ID", "0") or "0")
LOG_LEVEL = env("LOG_LEVEL", "INFO")

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
    handlers=[
        logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=5_000_000,
                                             backupCount=5, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("vroad_bot")


intents = discord.Intents.default()
intents.message_content = False


class VroadBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(command_prefix="!", intents=intents)
        self.store = AccountStore()
        self.statuses: dict[int, dict[str, VroadStatus]] = {}
        self.signup_lock = asyncio.Lock()
        self.takeover_lock = asyncio.Lock()
        # 石垢ファームの同時実行セマフォ (並列数は /周回設定 で変更可)
        self.farm_sem = asyncio.Semaphore(_pacing.get_parallel())
        # 石垢の無限作成ループ。1バッチ (並列数ぶん) が全て終わるたびに
        # 次のバッチを自動で作る。停止はパネルの 🛑 ボタンか /石垢無限停止。
        # {"enabled": bool, "user_id": int, "task": Task | None,
        #  "batches": int, "created": int}
        # 再起動するとループは止まる (実行中のバッチは on_ready で再開される)。
        self.stone_loop: dict[str, Any] = {
            "enabled": False, "user_id": 0, "task": None,
            "batches": 0, "created": 0,
        }
        # PayPay ログイン第1段階 (パスワード認証済み・OTL 待ち) の保持。
        # user_id(str) -> {"client": PayPay, "expires": float}
        self.paypay_pending_logins: dict[str, dict[str, Any]] = {}
        # 引き継ぎ成功後・入金待ちの代行。f"{user_id}:{login_id}" -> dict
        # 入金が完了するまでランナーは起動しない。
        self.paypay_pending_orders: dict[str, dict[str, Any]] = {}

    def get_status(self, uid: int, login_id: str) -> VroadStatus | None:
        return self.statuses.get(uid, {}).get(login_id)

    def set_status(self, uid: int, login_id: str, st: VroadStatus) -> None:
        self.statuses.setdefault(uid, {})[login_id] = st

    def running_statuses(self, uid: int) -> dict[str, VroadStatus]:
        return {lid: s for lid, s in self.statuses.get(uid, {}).items() if s.running}

    def refresh_farm_sem(self) -> None:
        """並列数の現在値に合わせてファーム用セマフォを作り直す。

        既に走っている/待っているファームは旧セマフォのまま完走し、
        次に開始するファームから新しい並列数が効く。
        """
        self.farm_sem = asyncio.Semaphore(_pacing.get_parallel())

    async def setup_hook(self) -> None:
        _pacing.apply_saved()
        self.refresh_farm_sem()
        self.add_view(SalesPanel())
        self.add_view(IssuePanel())
        self.add_view(StonePanel())
        self.add_view(EventPanel())
        if DISCORD_GUILD_ID:
            guild = discord.Object(id=DISCORD_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        log.info("slash commands synced")


bot = VroadBot()


async def _send_or_dm(interaction: discord.Interaction, content: str,
                       ephemeral: bool = True) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(content, ephemeral=ephemeral)
    except discord.HTTPException as e:
        log.warning("send fail: %s", e)


def _is_admin(interaction: discord.Interaction) -> bool:
    """管理者権限 (サーバー所有者 or Administrator 権限) 持ちか判定。
    default_permissions だけではオーバーライドされるケースがあるので関数内で再チェック。"""
    if interaction.guild is None:
        return False
    perms = getattr(interaction.user, "guild_permissions", None)
    if perms is None:
        return False
    return perms.administrator


# 料金は prices.py 経由で動的取得する (/料金変更 で変更可、再起動不要)。
# 旧コード互換のため名前だけ残すが、値は毎回取り直すこと。
def _price_rank() -> int:
    return _prices.price_rank()


def _price_per_10() -> int:
    return _prices.price_per_10_laps()


def _price_for_laps(laps: int) -> int:
    return _prices.price_for_laps(laps)


#: イベント単体代行の既定料金 (円)。/料金変更 (product_key) で変更可。
DEFAULT_EVENT_YAKYUBAN_PRICE = 200
DEFAULT_EVENT_SCENARIO_PRICE = 300


def _price_event_yakyuban() -> int:
    return _prices.product_price("event_yakyuban", DEFAULT_EVENT_YAKYUBAN_PRICE)


def _price_event_scenario() -> int:
    return _prices.product_price("event_scenario", DEFAULT_EVENT_SCENARIO_PRICE)


TEAM_NAMES = {
    1: "読売ジャイアンツ", 2: "阪神タイガース", 3: "中日ドラゴンズ",
    4: "横浜DeNAベイスターズ", 5: "広島東洋カープ", 6: "東京ヤクルトスワローズ",
    7: "北海道日本ハムファイターズ", 8: "東北楽天ゴールデンイーグルス",
    9: "埼玉西武ライオンズ", 10: "千葉ロッテマリーンズ",
    11: "オリックス・バファローズ", 12: "福岡ソフトバンクホークス",
}


# ---------------------------------------------------------------------------
# PayPay 決済 (自販機 Bot の paypaython 方式を移植)
#
# 販売者ログイン: /paypayログイン (管理者のみ)
#   モーダルで電話番号+パスワード → パスワード認証が通ったら、スマホに届く
#   OTL リンクをボタン→モーダルで貼り付けて認証完了。保存するのは
#   access_token / refresh_token のみで、パスワードは保存しない
#   (paypay_data.json、販売者の Discord ユーザー ID がキー)。
# 入金: 販売パネルの購入で料金 > 0 のときだけ、引き継ぎ確認のあとに
#   「PayPayで支払う」ボタン → リンク (+任意パスコード) 入力モーダル →
#   check_link で状態 PENDING / 金額 / パスコードを検証 → receive_link で
#   受け取ってから代行を開始する。料金 0 円なら決済は丸ごとスキップ。
# 販売者の特定: 環境変数 PAYPAY_SELLER_ID (Discord ユーザー ID) が最優先。
#   未設定なら、登録済みレコードが 1 件だけならその人、複数ある場合は
#   サーバーオーナーのレコードを使う。
# ---------------------------------------------------------------------------

try:
    import paypay_client
    from paypay_client import SellerPayPayError as _SellerPayPayError
    from paypay_client import error_message as _paypay_error_message
    from paypaython import PayPayLoginError as _PayPayLoginError
    _PAYPAY_AVAILABLE = True
except Exception as _paypay_import_error:  # 依存 (pkce 等) 未導入でも Bot 本体は起動する
    paypay_client = None  # type: ignore[assignment]
    _SellerPayPayError = Exception  # type: ignore[assignment,misc]
    _PayPayLoginError = Exception  # type: ignore[assignment,misc]
    _paypay_error_message = str  # type: ignore[assignment]
    _PAYPAY_AVAILABLE = False
    log.warning("paypaython を読み込めなかったため PayPay 決済は無効: %s",
                _paypay_import_error)

PAYPAY_LOGIN_TIMEOUT = 600  # OTL 認証の有効時間 (秒)。自販機 Bot と同じ


def _paypay_seller_id(guild: discord.Guild | None) -> str | None:
    """入金を受け取る販売者の Discord ユーザー ID を決める。"""
    if not _PAYPAY_AVAILABLE:
        return None
    data = paypay_client.load_paypay_data()
    env_id = env("PAYPAY_SELLER_ID")
    if env_id and str(env_id) in data:
        return str(env_id)
    if len(data) == 1:
        return next(iter(data))
    if guild is not None and str(guild.owner_id) in data:
        return str(guild.owner_id)
    return None


def _paypay_get_pending_login(user_id: str):
    entry = bot.paypay_pending_logins.get(user_id)
    if entry is None:
        return None
    if time.time() > entry["expires"]:
        del bot.paypay_pending_logins[user_id]
        return None
    return entry["client"]


def _paypay_clear_pending_login(user_id: str) -> None:
    bot.paypay_pending_logins.pop(user_id, None)


class PayPayLoginModal(discord.ui.Modal, title="PayPayログイン"):
    phone_input = discord.ui.TextInput(
        label="電話番号", placeholder="09012345678",
        required=True, max_length=15)
    password_input = discord.ui.TextInput(
        label="パスワード", placeholder="PayPayのパスワード",
        required=True, max_length=100)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # defer を最初に呼んでから PayPay へリクエストする (自販機 Bot と同じ)
        await interaction.response.defer(ephemeral=True)
        try:
            client = await paypay_client.start_login(
                self.phone_input.value.strip(), self.password_input.value)
        except Exception as e:
            embed = discord.Embed(
                title="PayPayログインエラー",
                description=f"```{_paypay_error_message(e)}```\n電話番号とパスワードが正しいか確認してください。",
                color=0xFF3333)
            return await interaction.followup.send(embed=embed, ephemeral=True)

        user_id = str(interaction.user.id)
        bot.paypay_pending_logins[user_id] = {
            "client": client, "expires": time.time() + PAYPAY_LOGIN_TIMEOUT}

        embed = discord.Embed(
            title="PayPay認証（2段階目）",
            description=(
                "パスワード認証が通りました。\n"
                "スマホのPayPayアプリに届いたログイン通知／リンクを開いて承認し、"
                "そのリンク（`https://www.paypay.ne.jp/portal/oauth2/l?id=...`）をコピーして、"
                "下のボタンから貼り付けてください。\n\n"
                "⏰ 有効時間は10分です。"),
            color=discord.Color.blue())
        await interaction.followup.send(
            embed=embed, view=PayPayOtlView(), ephemeral=True)


class PayPayOtlModal(discord.ui.Modal, title="PayPay OTL認証"):
    url_input = discord.ui.TextInput(
        label="ログインリンク",
        placeholder="https://www.paypay.ne.jp/portal/oauth2/l?id=...",
        required=True, max_length=500)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        user_id = str(interaction.user.id)

        pending = _paypay_get_pending_login(user_id)
        if pending is None:
            embed = discord.Embed(
                title="PayPayログインエラー",
                description="認証の有効時間（10分）が切れています。`/paypayログイン` からやり直してください。",
                color=discord.Color.red())
            return await interaction.followup.send(embed=embed, ephemeral=True)

        try:
            record = await paypay_client.complete_login(
                pending, self.url_input.value.strip())
        except Exception as e:
            embed = discord.Embed(
                title="PayPayログインエラー",
                description=f"```{_paypay_error_message(e)}```\nリンクが正しいか確認して、もう一度ボタンから入力してください。",
                color=discord.Color.red())
            return await interaction.followup.send(embed=embed, ephemeral=True)

        # トークンのみ保存する (パスワードは保存しない)
        paypay_data = paypay_client.load_paypay_data()
        paypay_data[user_id] = record
        paypay_client.save_paypay_data(paypay_data)
        _paypay_clear_pending_login(user_id)

        embed = discord.Embed(
            title="PayPay登録完了",
            description=("PayPayアカウントの登録が完了しました。\n"
                         "トークンの有効期限が近づくと自動で更新されます。"
                         "切れた場合はもう一度 `/paypayログイン` を実行してください。"),
            color=discord.Color.green())
        await interaction.followup.send(embed=embed, ephemeral=True)


class PayPayOtlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=PAYPAY_LOGIN_TIMEOUT)

    @discord.ui.button(label="ログインリンクを入力",
                       style=discord.ButtonStyle.primary)
    async def open_modal(self, interaction: discord.Interaction,
                         _: discord.ui.Button):
        if _paypay_get_pending_login(str(interaction.user.id)) is None:
            return await interaction.response.send_message(
                "この認証はあなた宛てのものではないか、有効時間が切れています。`/paypayログイン` からやり直してください。",
                ephemeral=True)
        await interaction.response.send_modal(PayPayOtlModal())


@bot.tree.command(name="paypayログイン",
                  description="(管理者) 販売者の PayPay アカウントを登録")
@app_commands.default_permissions(administrator=True)
async def psp_paypay_login(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    if not _PAYPAY_AVAILABLE:
        await _send_or_dm(
            interaction,
            "❌ PayPay ライブラリ (paypaython) が読み込めていません。"
            "`pip install -r requirements.txt` を実行してから再起動してください")
        return
    # モーダルを使うことで、コマンド受信→応答の 3 秒制限を回避する
    await interaction.response.send_modal(PayPayLoginModal())


@bot.tree.command(name="paypay確認",
                  description="(管理者) 販売者の PayPay 登録状態を確認")
@app_commands.default_permissions(administrator=True)
async def psp_paypay_status(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    if not _PAYPAY_AVAILABLE:
        await _send_or_dm(interaction, "❌ PayPay ライブラリが読み込めていません")
        return
    await interaction.response.defer(ephemeral=True)
    user_id = str(interaction.user.id)
    if paypay_client.get_record(user_id) is None:
        return await interaction.followup.send(
            "PayPayは未登録です。`/paypayログイン` で登録してください。",
            ephemeral=True)
    try:
        profile = await paypay_client.get_profile(user_id)
    except _SellerPayPayError as e:
        return await interaction.followup.send(str(e), ephemeral=True)
    except Exception as e:
        return await interaction.followup.send(
            f"確認に失敗しました: {_paypay_error_message(e)}", ephemeral=True)
    if profile is None:
        return await interaction.followup.send(
            "PayPayは未登録です。`/paypayログイン` で登録してください。",
            ephemeral=True)
    embed = discord.Embed(
        title="PayPay登録済み",
        description=f"アカウント名: `{profile.name}`\nログインは有効です。",
        color=discord.Color.green())
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="paypayログアウト",
                  description="(管理者) 保存済みの PayPay ログイン情報を削除")
@app_commands.default_permissions(administrator=True)
async def psp_paypay_logout(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    if not _PAYPAY_AVAILABLE:
        await _send_or_dm(interaction, "❌ PayPay ライブラリが読み込めていません")
        return
    user_id = str(interaction.user.id)
    paypay_data = paypay_client.load_paypay_data()
    if user_id not in paypay_data:
        return await interaction.response.send_message(
            "PayPayは登録されていません。", ephemeral=True)
    del paypay_data[user_id]
    paypay_client.save_paypay_data(paypay_data)
    _paypay_clear_pending_login(user_id)
    await interaction.response.send_message(
        "PayPayのログイン情報を削除しました。", ephemeral=True)


async def _verify_and_receive_paypay(
        interaction: discord.Interaction, price: int,
        pay_link: str | None, passcode: str | None = None) -> bool:
    """PayPay リンクの検証と受け取り (自販機 Bot の process_purchase と同じ流れ)。

    呼び出し前に interaction を defer しておくこと。
    エラー時は followup で理由を送って False を返す。料金 0 円は常に True。
    """
    if price <= 0:
        return True
    if not _PAYPAY_AVAILABLE:
        await interaction.followup.send(
            "❌ PayPay ライブラリが読み込めていないため、決済できません。"
            "管理者に連絡してください。", ephemeral=True)
        return False
    if not pay_link or not pay_link.strip():
        await interaction.followup.send(
            "❌ PayPayの受け取りリンクを入力してください。", ephemeral=True)
        return False

    seller_id = _paypay_seller_id(interaction.guild)
    if not seller_id:
        await interaction.followup.send(
            "❌ 販売者のPayPayアカウントが設定されていません。"
            "管理者は `/paypayログイン` で登録してください。",
            ephemeral=True)
        return False

    try:
        link_info = await paypay_client.check_link(seller_id, pay_link.strip())
    except _SellerPayPayError as e:
        await interaction.followup.send(f"❌ {e}", ephemeral=True)
        return False

    order_status = (link_info.raw.get("payload") or {}).get("orderStatus")
    if order_status != "PENDING":
        await interaction.followup.send(
            "❌ このPayPayリンクは既に受け取り済みか、期限切れです。"
            "新しいリンクを入力してください。", ephemeral=True)
        return False

    if link_info.amount < price:
        await interaction.followup.send(
            f"❌ 金額が不足しています。\n"
            f"必要な金額: {price:,}円\nあなたの支払額: {link_info.amount:,}円",
            ephemeral=True)
        return False

    if link_info.has_password and not passcode:
        await interaction.followup.send(
            "❌ このリンクにはパスコードが設定されています。"
            "パスコードも入力してください。", ephemeral=True)
        return False

    try:
        await paypay_client.receive_link(
            seller_id, pay_link.strip(), passcode, link_info.raw)
    except _SellerPayPayError as e:
        await interaction.followup.send(
            f"❌ PayPay決済の処理に失敗しました。\n{e}", ephemeral=True)
        return False

    return True


class PayPayLinkModal(discord.ui.Modal, title="PayPay決済"):
    paypay_input = discord.ui.TextInput(
        label="PayPayリンク",
        placeholder="https://pay.paypay.ne.jp/...",
        required=True, max_length=500)
    passcode_input = discord.ui.TextInput(
        label="リンクのパスコード（設定している場合のみ）",
        placeholder="パスコードを設定していないリンクは空欄",
        required=False, max_length=20)

    def __init__(self, order_key: str):
        super().__init__()
        self.order_key = order_key

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        order = bot.paypay_pending_orders.get(self.order_key)
        if order is None or order["user_id"] != interaction.user.id:
            await interaction.followup.send(
                "❌ この支払い手続きは期限切れです。"
                "販売パネルからやり直してください。", ephemeral=True)
            return
        paid = await _verify_and_receive_paypay(
            interaction, order["price"], self.paypay_input.value,
            self.passcode_input.value.strip() or None)
        if not paid:
            # pending は残すので、ボタンからリンクを入れ直して再試行できる
            return
        bot.paypay_pending_orders.pop(self.order_key, None)
        await interaction.followup.send(
            f"✅ PayPayで {order['price']:,}円 の入金を確認しました。"
            "代行を開始します。", ephemeral=True)
        if order.get("event_kind"):
            # イベント単体代行 (野球盤 / シナリオ)
            await _start_event_run(
                interaction, order["acc"], order["res"], order["product_label"],
                order["event_kind"], order["use_energy"], order["price"])
        else:
            await _start_takeover_run(
                interaction, order["acc"], order["res"], order["product_label"],
                order["laps"], order["use_energy"], order["price"])


class PayPayConfirmView(discord.ui.View):
    """入金待ちの確認ビュー。「PayPayで支払う」ボタンからリンク入力モーダルを開く。"""

    def __init__(self, order_key: str):
        super().__init__(timeout=600)
        self.order_key = order_key

    @discord.ui.button(label="💴 PayPayで支払う",
                       style=discord.ButtonStyle.green)
    async def pay_btn(self, interaction: discord.Interaction,
                      _: discord.ui.Button):
        order = bot.paypay_pending_orders.get(self.order_key)
        if order is None or order["user_id"] != interaction.user.id:
            return await interaction.response.send_message(
                "この支払い手続きは期限切れです。販売パネルからやり直してください。",
                ephemeral=True)
        await interaction.response.send_modal(PayPayLinkModal(self.order_key))


def _build_lap_takeover_modal(default_laps: int, use_energy: bool,
                               product_label: str) -> type:
    class LapTakeover(discord.ui.Modal, title=f"引き継ぎ入力 ({product_label})"):
        inheritance_id = discord.ui.TextInput(
            label="引き継ぎコード (trans_cd, 8 文字)",
            placeholder="例: 4ghszm7k",
            required=True, min_length=4, max_length=16,
        )
        password = discord.ui.TextInput(
            label="引き継ぎパスワード",
            placeholder="データ引き継ぎ設定で設定したパスワード",
            required=True, min_length=4, max_length=64,
        )
        laps = discord.ui.TextInput(
            label="周回数 (10単位)", placeholder=str(default_laps),
            required=True, min_length=1, max_length=5, default=str(default_laps),
        )

        async def on_submit(self, interaction: discord.Interaction) -> None:
            try:
                n = int(self.laps.value)
            except Exception:
                await interaction.response.send_message("周回数が不正", ephemeral=True)
                return
            await _run_takeover(interaction, self.inheritance_id.value.strip(),
                                self.password.value.strip(), n, use_energy,
                                product_label)
    return LapTakeover


async def _run_takeover(interaction: discord.Interaction,
                        inheritance_id: str, password: str,
                        laps: int, use_energy: bool, product_label: str) -> None:
    from psp_client import PspClient, PspApiError
    from device_profiles import pick as pick_profile
    from account_creator import new_device_unique_id

    await interaction.response.defer(ephemeral=True)

    prof = pick_profile()
    device_id = new_device_unique_id()
    async with PspClient(login_id="", token="", device_unique_id=device_id,
                         d9_val="error:empty uc.", user_agent=prof.user_agent()) as c:
        try:
            await c.get_system_info()
        except PspApiError:
            pass
        async with bot.takeover_lock:
            res = await c.takeover_by_password(inheritance_id, password)

    if not res.get("ok"):
        step = res.get("step", "?")
        await interaction.followup.send(
            f"❌ 引き継ぎ失敗 ({step}):\n" + "\n".join(res.get("errors", []))[:1500],
            ephemeral=True)
        return

    acc = Account(
        discord_user_id=interaction.user.id,
        login_id=res["login_id"], token=res["token"],
        device_unique_id=device_id,
        user_agent=prof.user_agent(), device_name=prof.model,
        note=f"{product_label} ({laps}周 / エナジー{'有' if use_energy else '無'})",
        use_energy=use_energy,
        target_laps=laps,
    )
    bot.store.add(acc)

    price = _price_for_laps(laps) if product_label.startswith("★M") else _price_rank()
    if price > 0:
        # 有料商品: 入金が完了するまで代行を開始しない。
        # 引き継ぎ自体は確認済みなので、支払いだけ済ませれば即開始できる。
        order_key = f"{interaction.user.id}:{res['login_id']}"
        bot.paypay_pending_orders[order_key] = {
            "user_id": interaction.user.id,
            "acc": acc, "res": res, "product_label": product_label,
            "laps": laps, "use_energy": use_energy, "price": price,
            "created": time.time(),
        }
        embed = discord.Embed(
            title="💴 お支払い確認",
            description=(
                f"引き継ぎを確認しました。\n"
                f"商品: **{product_label}**\n"
                f"金額: **{price:,}円**\n\n"
                "下のボタンから PayPay の受け取りリンクを送ると、"
                "入金を確認して自動で代行を開始します。\n"
                "⏰ 支払い手続きの有効時間は10分です。"),
            color=0x5865F2)
        await interaction.followup.send(
            embed=embed, view=PayPayConfirmView(order_key), ephemeral=True)
        return

    await _start_takeover_run(
        interaction, acc, res, product_label, laps, use_energy, price)


async def _start_takeover_run(interaction: discord.Interaction,
                              acc: Account, res: dict[str, Any],
                              product_label: str, laps: int,
                              use_energy: bool, price: int) -> None:
    """引き継ぎ済みアカウントの代行を開始する。

    無料 (0円) なら _run_takeover から直接、有料なら PayPay の入金確認後に
    PayPayLinkModal から呼ばれる。interaction は defer 済みのこと。
    """
    prev = res.get("preview") or {}
    raw = res.get("raw") or {}
    user = interaction.user

    team_name = TEAM_NAMES.get(prev.get("team_id"), f"team_id={prev.get('team_id')}")
    status_embed = discord.Embed(title="🔗 引き継ぎ成功 — アカウント情報", color=0x00C851)
    status_embed.add_field(name="プレイヤー名", value=prev.get("user_name", "-"), inline=True)
    status_embed.add_field(name="球団", value=team_name, inline=True)
    status_embed.add_field(name="プレイヤー Lv", value=str(prev.get("level", "-")), inline=True)
    status_embed.add_field(name="登録日", value=prev.get("regist_time", "-"), inline=True)
    status_embed.add_field(name="最終ログイン", value=prev.get("last_access", "-"), inline=True)
    status_embed.add_field(
        name="BAN 状態",
        value=f"あり ⚠ 回数={prev.get('ban_cnt')}" if prev.get("ban") else "なし",
        inline=True)
    status_embed.add_field(
        name="削除リクエスト",
        value="あり ⚠" if raw.get("request_user_delete") else "なし",
        inline=True)
    status_embed.add_field(
        name="引き継ぎ残回数",
        value=str(raw.get("remaining", "-")),
        inline=True)
    status_embed.add_field(name="商品", value=product_label, inline=False)
    status_embed.add_field(
        name="目標周回",
        value=f"{laps} 周 (エナジー{'有' if use_energy else '無'})",
        inline=False)
    try:
        await user.send(embed=status_embed,
                         view=DMControlView(interaction.user.id, res["login_id"]))
    except discord.HTTPException:
        pass

    status = VroadStatus(account=acc, store=bot.store)
    delivered = {"count": 0}

    async def on_event(kind: str, payload: dict[str, Any]) -> None:
        if kind == "vroad_status" and payload.get("rem_cnt") == 0:
            delivered["count"] += 1
            try:
                await user.send(f"🏆 {delivered['count']}/{laps} 周完了")
            except discord.HTTPException:
                pass
            if delivered["count"] >= laps:
                status.request_stop(f"目標 {laps} 周達成")
        elif kind == "session_end":
            try:
                await user.send(
                    f"✅ {product_label} 代行完了\n"
                    f"周回 {delivered['count']}/{laps}\n"
                    f"引き継ぎ ID/パスワードはそのまま有効、Bot 側データは削除します。")
            except discord.HTTPException:
                pass
            bot.store.remove(interaction.user.id, acc.login_id)

    status.on_event = on_event
    runner = VroadRunner(status)
    status.task = asyncio.create_task(runner.run(), name=f"takeover-{acc.login_id}")
    bot.set_status(interaction.user.id, acc.login_id, status)

    await interaction.followup.send(
        f"✅ {product_label} 代行開始\n"
        f"login_id = `{res['login_id']}` 周回 {laps} 料金 {price:,} 円\n"
        f"進捗は DM に流します",
        ephemeral=True)


class DMControlView(discord.ui.View):
    """顧客の DM に添付するコントロールボタン (状況/停止)。
    custom_id に login_id を埋めて誰の代行かを識別。"""

    def __init__(self, uid: int, login_id: str):
        super().__init__(timeout=None)
        self.uid = uid
        self.login_id = login_id
        # 動的 custom_id を 2 ボタンに割り当て
        self.children[0].custom_id = f"ctrl_status_{uid}_{login_id}"
        self.children[1].custom_id = f"ctrl_stop_{uid}_{login_id}"

    @discord.ui.button(label="📊 進捗確認", style=discord.ButtonStyle.primary)
    async def status_btn(self, interaction: discord.Interaction, _: discord.ui.Button):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("他人の代行は操作できません", ephemeral=True)
            return
        st = bot.get_status(self.uid, self.login_id)
        if not st:
            await interaction.response.send_message("履歴がありません", ephemeral=True)
            return
        s = st.stats
        elapsed = int((s.finished_at or time.time()) - s.started_at)
        state = "▶ 稼働中" if st.running else "■ 停止"
        event_lines = ""
        if s.yakyuban_total:
            event_lines += f"野球盤: {s.yakyuban_done}/{s.yakyuban_total}\n"
        if s.scenario_total:
            event_lines += f"シナリオ: {s.scenario_done}/{s.scenario_total}\n"
        body = (
            f"{state}  `{self.login_id}`\n"
            f"試合: {s.matches_done}  (勝 {s.matches_won} / 負 {s.matches_lost})\n"
            f"現在: {s.phase}\n"
            f"{event_lines}"
            f"経過: {elapsed}s\n"
            f"スタミナ: {s.last_stamina}  エナジー: {s.last_energy}  Vメダル: {s.last_medal}\n"
            f"停止理由: {s.stopped_reason or '-'}"
        )
        await interaction.response.send_message(body, ephemeral=False)

    @discord.ui.button(label="🛑 代行停止", style=discord.ButtonStyle.danger)
    async def stop_btn(self, interaction: discord.Interaction, _: discord.ui.Button):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("他人の代行は停止できません", ephemeral=True)
            return
        st = bot.get_status(self.uid, self.login_id)
        if not st or not st.running:
            await interaction.response.send_message("稼働中の代行はありません", ephemeral=True)
            return
        st.request_stop("customer_dm")
        await interaction.response.send_message(
            f"🛑 停止要求を受け付けました。現在試合終了後に停止します。", ephemeral=False)


async def _on_panel_status(interaction: discord.Interaction) -> None:
    """販売パネルの「📊 進行状況」ボタン。

    押した人本人にだけ見える ephemeral で、その人の稼働中代行の進み具合を返す。
    他人の進行状況は見えない。終了通知は従来どおり DM で送る (ここは見に行く用)。
    """
    running = bot.running_statuses(interaction.user.id)
    ready = _stone_ready_accounts(interaction.user.id)
    if not running and not ready:
        await interaction.response.send_message(
            "現在稼働中の代行はありません", ephemeral=True)
        return
    embed = discord.Embed(title="📊 あなたの代行の進行状況", color=0x5865F2)
    if ready:
        embed.add_field(
            name="📤 取り出し可能",
            value=f"完成済みアカウント: {len(ready)} 件\n"
                  "パネルの 📤 取り出しボタンで取り出せます。",
            inline=False)
    loop = bot.stone_loop
    if loop.get("enabled"):
        embed.add_field(
            name="🔁 無限作成",
            value=f"稼働中 (バッチ {loop.get('batches', 0)} 完了 / 累計 {loop.get('created', 0)} 垢)\n"
                  "止めるときはパネルの 🛑 ボタンか /石垢無限停止",
            inline=False)
    for login_id, st in running.items():
        s = st.stats
        elapsed = max(0, int(time.time() - s.started_at))
        eh, em = elapsed // 3600, (elapsed % 3600) // 60
        elapsed_txt = f"{eh}時間{em}分" if eh else f"{em}分"
        target = st.account.target_laps or 0
        laps_txt = f"{s.laps_done} / {target} 周" if target else f"{s.laps_done} 周"
        lines = [
            f"試合: {s.matches_done} 試合 ({s.matches_won}勝 {s.matches_lost}敗)",
            f"周回: {laps_txt}",
            f"現在: {s.phase}",
        ]
        if s.yakyuban_total:
            lines.append(f"野球盤: {s.yakyuban_done}/{s.yakyuban_total}")
        if s.scenario_total:
            lines.append(f"シナリオ: {s.scenario_done}/{s.scenario_total}")
        lines.append(f"経過: {elapsed_txt}")
        if s.last_stamina is not None:
            lines.append(f"スタミナ: {s.last_stamina}")
        if s.last_medal is not None:
            lines.append(f"メダル: {s.last_medal}")
        if st.account.energy_target:
            lines.append(
                f"エナジー: {s.energy_total} / {st.account.energy_target}"
                f" (残高 {s.last_energy or 0} + 未受取ギフト {s.gift_energy})")
        elif getattr(st.account, "farm_clear", False):
            lines.append(
                f"エナジー: {s.energy_total}"
                f" (残高 {s.last_energy or 0} + 未受取ギフト {s.gift_energy})"
                f" / ★8クリアまで")
        if s.last_error:
            lines.append(f"⚠️ 直近エラー: {s.last_error[:80]}")
        embed.add_field(name=f"`{login_id}`", value="\n".join(lines), inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


class SalesPanel(discord.ui.View):
    """販売パネル。ボタンラベルの金額は生成時点の料金で作る。

    料金変更後に /販売パネル で設置し直せば、新しい金額のパネルになる
    (投稿済みメッセージのラベルは Discord の仕様で後から変えられない)。
    custom_id は従来どおりなので、古いパネルのボタンも動き続ける。
    """

    def __init__(self):
        super().__init__(timeout=None)
        rank = _price_rank()
        p10 = _price_per_10()
        specs = [
            (f"★1〜★8 各1回 日本一 ({rank}円)", discord.ButtonStyle.danger,
             "buy_rank", 1, False, "★1〜★8 各1回"),
            (f"★M 10周 ({p10}円)", discord.ButtonStyle.primary,
             "buy_m10", 10, False, "★M 10周"),
            (f"★M 20周 ({p10 * 2}円)", discord.ButtonStyle.primary,
             "buy_m20", 20, False, "★M 20周"),
            (f"★M 30周 ({p10 * 3}円)", discord.ButtonStyle.primary,
             "buy_m30", 30, False, "★M 30周"),
            ("★M 周回数カスタム", discord.ButtonStyle.success,
             "buy_mcustom", 10, False, "★M カスタム"),
            (f"エナジーあり ★1〜★8 ({rank}円)", discord.ButtonStyle.secondary,
             "buy_rank_eng", 1, True, "★1〜★8 エナジー有"),
        ]
        for label, style, cid, laps, use_energy, product in specs:
            btn = discord.ui.Button(label=label, style=style, custom_id=cid)
            btn.callback = self._make_callback(laps, use_energy, product)
            self.add_item(btn)
        status_btn = discord.ui.Button(label="📊 進行状況",
                                       style=discord.ButtonStyle.secondary,
                                       custom_id="panel_status")
        status_btn.callback = _on_panel_status
        self.add_item(status_btn)

    @staticmethod
    def _make_callback(laps: int, use_energy: bool, product: str):
        async def _cb(interaction: discord.Interaction) -> None:
            Modal = _build_lap_takeover_modal(laps, use_energy, product)
            await interaction.response.send_modal(Modal())
        return _cb


@bot.tree.command(name="販売パネル",
                  description="販売パネルを設置 (サーバー管理者向け)")
@app_commands.default_permissions(administrator=True)
async def psp_panel(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    embed = discord.Embed(
        title="🏆 プロスピA Vロード 日本一 代行サービス",
        description=(
            "**Vロード (ペナント)** を自動で周回代行します。\n"
            "試合進行・助っ人選択・オーダー調整まで全て自動、"
            "お客様は結果だけ受け取れます。"
        ),
        color=0xFFD700,
    )
    embed.add_field(
        name="💰 料金",
        value=(
            "```\n"
            f"★1〜★8 各1回 日本一    {_price_rank()}円\n"
            f"★M 10周              {_price_per_10()*1:>7,}円\n"
            f"★M 20周              {_price_per_10()*2:>7,}円\n"
            f"★M 30周              {_price_per_10()*3:>7,}円\n"
            f"★M 100周             {_price_per_10()*10:>7,}円\n"
            f"★M 10000周           {_price_per_10()*1000:>7,}円\n"
            "```"
        ),
        inline=False)
    embed.add_field(
        name="⏱ 速度の目安",
        value=(
            "・1 周 = 約 **2 時間** (日本一 28 勝達成まで)\n"
            "・エナジーあり: 最速 **1 時間/周**\n"
            "・エナジーなし: **2〜7 時間/周**\n"
            "・1 日 80 試合 / 1 セッション 40 試合まで"
        ),
        inline=False)
    embed.add_field(
        name="🎁 エナジー使用について",
        value=(
            "・**使用あり**: 10 周で約 350 エナジー、高速完了\n"
            "・**使用なし**: 時間はかかるが安全・エナジー温存"
        ),
        inline=False)
    embed.add_field(
        name="⚠ 制約事項",
        value=(
            "・**引き継ぎコード + パスワード**が必須 (アプリ内で発行)\n"
            "・**プレイヤー Lv.5 前後** で Vロード解放\n"
            "・**BAN リスクはお客様負担**\n"
            "・途中停止可、完了分の返金なし"
        ),
        inline=False)
    embed.add_field(
        name="📝 ご依頼の流れ",
        value=(
            "1️⃣ 下のボタンから商品を選択\n"
            "2️⃣ 引き継ぎコード (`trans_cd`, 8 文字) + パスワード入力\n"
            "3️⃣ 有料商品は **PayPay リンクでお支払い** (リンクを送ると自動で入金確認、0円商品は不要)\n"
            "4️⃣ 入金確認後に自動代行開始、試合ごとの進捗は **DM にリアルタイム配信**\n"
            "5️⃣ 完了後 DM で最終通知"
        ),
        inline=False)
    embed.set_footer(text="👇 ご依頼はこちらから 👇")

    await interaction.channel.send(embed=embed, view=SalesPanel())
    await interaction.response.send_message("販売パネルを設置した", ephemeral=True)


# ------------------------------------------------------------------
# イベント単体代行 (野球盤 / シナリオ) — 顧客向けパネル
# ------------------------------------------------------------------
EVENT_LABELS = {
    "yakyuban": "⚾ 野球盤 全クリ",
    "scenario": "📖 シナリオ 全クリ",
}


def _build_event_takeover_modal(event_kind: str, use_energy: bool,
                                product_label: str) -> type:
    class EventTakeover(discord.ui.Modal, title=f"引き継ぎ入力 ({product_label})"):
        inheritance_id = discord.ui.TextInput(
            label="引き継ぎコード (trans_cd, 8 文字)",
            placeholder="例: 4ghszm7k",
            required=True, min_length=4, max_length=16,
        )
        password = discord.ui.TextInput(
            label="引き継ぎパスワード",
            placeholder="データ引き継ぎ設定で設定したパスワード",
            required=True, min_length=4, max_length=64,
        )

        async def on_submit(self, interaction: discord.Interaction) -> None:
            await _run_event_takeover(
                interaction, self.inheritance_id.value.strip(),
                self.password.value.strip(), event_kind, use_energy,
                product_label)
    return EventTakeover


async def _run_event_takeover(interaction: discord.Interaction,
                              inheritance_id: str, password: str,
                              event_kind: str, use_energy: bool,
                              product_label: str) -> None:
    """イベント単体代行の引き継ぎ確認 → (有料なら) PayPay → 代行開始。"""
    from psp_client import PspClient, PspApiError
    from device_profiles import pick as pick_profile
    from account_creator import new_device_unique_id

    await interaction.response.defer(ephemeral=True)

    prof = pick_profile()
    device_id = new_device_unique_id()
    async with PspClient(login_id="", token="", device_unique_id=device_id,
                         d9_val="error:empty uc.", user_agent=prof.user_agent()) as c:
        try:
            await c.get_system_info()
        except PspApiError:
            pass
        async with bot.takeover_lock:
            res = await c.takeover_by_password(inheritance_id, password)

    if not res.get("ok"):
        step = res.get("step", "?")
        await interaction.followup.send(
            f"❌ 引き継ぎ失敗 ({step}):\n" + "\n".join(res.get("errors", []))[:1500],
            ephemeral=True)
        return

    acc = Account(
        discord_user_id=interaction.user.id,
        login_id=res["login_id"], token=res["token"],
        device_unique_id=device_id,
        user_agent=prof.user_agent(), device_name=prof.model,
        note=f"{product_label} (エナジー{'有' if use_energy else '無'})",
        use_energy=use_energy,
    )
    bot.store.add(acc)

    price = (_price_event_yakyuban() if event_kind == "yakyuban"
             else _price_event_scenario())
    if price > 0:
        # 有料商品: 入金が完了するまで代行を開始しない。
        order_key = f"{interaction.user.id}:{res['login_id']}"
        bot.paypay_pending_orders[order_key] = {
            "user_id": interaction.user.id,
            "acc": acc, "res": res, "product_label": product_label,
            "event_kind": event_kind, "use_energy": use_energy,
            "price": price, "created": time.time(),
        }
        embed = discord.Embed(
            title="💴 お支払い確認",
            description=(
                f"引き継ぎを確認しました。\n"
                f"商品: **{product_label}**\n"
                f"金額: **{price:,}円**\n\n"
                "下のボタンから PayPay の受け取りリンクを送ると、"
                "入金を確認して自動で代行を開始します。\n"
                "⏰ 支払い手続きの有効時間は10分です。"),
            color=0x5865F2)
        await interaction.followup.send(
            embed=embed, view=PayPayConfirmView(order_key), ephemeral=True)
        return

    await _start_event_run(
        interaction, acc, res, product_label, event_kind, use_energy, price)


async def _start_event_run(interaction: discord.Interaction,
                           acc: Account, res: dict[str, Any],
                           product_label: str, event_kind: str,
                           use_energy: bool, price: int) -> None:
    """引き継ぎ済みアカウントのイベント単体代行を開始する。

    無料 (0円) なら _run_event_takeover から直接、有料なら PayPay の
    入金確認後に PayPayLinkModal から呼ばれる。interaction は defer 済みのこと。
    """
    prev = res.get("preview") or {}
    raw = res.get("raw") or {}
    user = interaction.user

    team_name = TEAM_NAMES.get(prev.get("team_id"), f"team_id={prev.get('team_id')}")
    status_embed = discord.Embed(title="🔗 引き継ぎ成功 — アカウント情報", color=0x00C851)
    status_embed.add_field(name="プレイヤー名", value=prev.get("user_name", "-"), inline=True)
    status_embed.add_field(name="球団", value=team_name, inline=True)
    status_embed.add_field(name="プレイヤー Lv", value=str(prev.get("level", "-")), inline=True)
    status_embed.add_field(name="登録日", value=prev.get("regist_time", "-"), inline=True)
    status_embed.add_field(name="最終ログイン", value=prev.get("last_access", "-"), inline=True)
    status_embed.add_field(
        name="BAN 状態",
        value=f"あり ⚠ 回数={prev.get('ban_cnt')}" if prev.get("ban") else "なし",
        inline=True)
    status_embed.add_field(
        name="削除リクエスト",
        value="あり ⚠" if raw.get("request_user_delete") else "なし",
        inline=True)
    status_embed.add_field(
        name="引き継ぎ残回数",
        value=str(raw.get("remaining", "-")),
        inline=True)
    status_embed.add_field(name="商品", value=product_label, inline=False)
    status_embed.add_field(
        name="エナジー使用",
        value="あり" if use_energy else "なし",
        inline=False)
    try:
        await user.send(embed=status_embed,
                         view=DMControlView(interaction.user.id, res["login_id"]))
    except discord.HTTPException:
        pass

    status = VroadStatus(account=acc, store=bot.store)
    done = {"event": False}

    async def on_event(kind: str, payload: dict[str, Any]) -> None:
        if kind == "event_done":
            done["event"] = True
            try:
                await user.send(
                    f"✅ {product_label} 代行完了\n"
                    f"クリア: {payload.get('result')}\n"
                    f"エナジー残高: {payload.get('energy')}\n"
                    f"引き継ぎ ID/パスワードはそのまま有効、Bot 側データは削除します。")
            except discord.HTTPException:
                pass
        elif kind == "session_end":
            if not done["event"]:
                try:
                    await user.send(
                        f"⚠️ {product_label} 代行が停止しました\n"
                        f"理由: {payload.get('reason') or '不明'}\n"
                        f"引き継ぎ ID/パスワードはそのまま有効です。")
                except discord.HTTPException:
                    pass
            bot.store.remove(interaction.user.id, acc.login_id)

    status.on_event = on_event
    runner = VroadRunner(status)
    status.task = asyncio.create_task(
        runner.run_event_only(event_kind),
        name=f"event-{event_kind}-{acc.login_id}")
    bot.set_status(interaction.user.id, acc.login_id, status)

    await interaction.followup.send(
        f"✅ {product_label} 代行開始\n"
        f"login_id = `{res['login_id']}` 料金 {price:,} 円\n"
        f"進捗は DM に流します",
        ephemeral=True)


class EventPanel(discord.ui.View):
    """イベント単体代行パネル。野球盤 / シナリオの全クリを販売する。

    ボタンラベルの金額は生成時点の料金で作る。
    料金変更後に /イベントパネル で設置し直せば、新しい金額のパネルになる。
    """

    def __init__(self):
        super().__init__(timeout=None)
        yk = _price_event_yakyuban()
        sc = _price_event_scenario()
        specs = [
            (f"⚾ 野球盤 全クリ ({yk}円)", discord.ButtonStyle.primary,
             "buy_event_yakyuban", "yakyuban", False, "⚾ 野球盤 全クリ"),
            (f"⚾ 野球盤 全クリ・エナジーあり ({yk}円)", discord.ButtonStyle.secondary,
             "buy_event_yakyuban_eng", "yakyuban", True, "⚾ 野球盤 全クリ エナジー有"),
            (f"📖 シナリオ 全クリ ({sc}円)", discord.ButtonStyle.primary,
             "buy_event_scenario", "scenario", False, "📖 シナリオ 全クリ"),
            (f"📖 シナリオ 全クリ・エナジーあり ({sc}円)", discord.ButtonStyle.secondary,
             "buy_event_scenario_eng", "scenario", True, "📖 シナリオ 全クリ エナジー有"),
        ]
        for label, style, cid, kind, use_energy, product in specs:
            btn = discord.ui.Button(label=label, style=style, custom_id=cid)
            btn.callback = self._make_callback(kind, use_energy, product)
            self.add_item(btn)
        status_btn = discord.ui.Button(label="📊 進行状況",
                                       style=discord.ButtonStyle.secondary,
                                       custom_id="event_panel_status")
        status_btn.callback = _on_panel_status
        self.add_item(status_btn)

    @staticmethod
    def _make_callback(event_kind: str, use_energy: bool, product: str):
        async def _cb(interaction: discord.Interaction) -> None:
            Modal = _build_event_takeover_modal(event_kind, use_energy, product)
            await interaction.response.send_modal(Modal())
        return _cb


@bot.tree.command(name="イベントパネル",
                  description="イベント単体代行パネルを設置 (サーバー管理者向け)")
@app_commands.default_permissions(administrator=True)
async def psp_event_panel(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    yk = _price_event_yakyuban()
    sc = _price_event_scenario()
    embed = discord.Embed(
        title="🎪 プロスピA イベント全クリ 代行サービス",
        description=(
            "**野球盤 / シナリオプレイ** を自動で全クリ代行します。\n"
            "Vロードは回さず、イベントだけをクリアします。"
        ),
        color=0x57F287)
    embed.add_field(
        name="💰 料金",
        value=(
            "```\n"
            f"⚾ 野球盤 全クリ      {yk:,}円\n"
            f"📖 シナリオ 全クリ    {sc:,}円\n"
            "```\n"
            "エナジーあり・なしで料金は変わりません。"
        ),
        inline=False)
    embed.add_field(
        name="📝 ご依頼の流れ",
        value=(
            "1️⃣ 下のボタンから商品を選択\n"
            "2️⃣ 引き継ぎコード (`trans_cd`, 8 文字) + パスワード入力\n"
            "3️⃣ 有料商品は **PayPay リンクでお支払い** (リンクを送ると自動で入金確認、0円商品は不要)\n"
            "4️⃣ 入金確認後に自動代行開始、完了は **DM で通知**\n"
            "5️⃣ 完了後 DM で最終通知"
        ),
        inline=False)
    embed.add_field(
        name="⚠ 制約事項",
        value=(
            "・**引き継ぎコード + パスワード**が必須 (アプリ内で発行)\n"
            "・**BAN リスクはお客様負担**\n"
            "・途中停止可、完了分の返金なし\n"
            "・ロック中のステージ / シナリオは解放後に改めてご依頼ください"
        ),
        inline=False)
    embed.set_footer(text="👇 ご依頼はこちらから 👇")

    await interaction.channel.send(embed=embed, view=EventPanel())
    await interaction.response.send_message("イベントパネルを設置した", ephemeral=True)


# (顧客用スラッシュコマンドは廃止 — DM 内のボタンで操作完結)


async def _issue_new_account(user: discord.abc.User) -> str:
    """新規発行を実行し、引き継ぎ情報を user の DM に送る。結果文を返す。

    /新規発行 コマンドと発行パネルのボタンで共用する。
    """
    from account_creator import create_full_account

    async with bot.signup_lock:
        full = await create_full_account()

    if not full.get("ok"):
        errors = full.get("errors", [])
        partial = ""
        if full.get("login_id"):
            partial = (f"\n発行済み login_id = `{full['login_id']}`"
                       f"\ntrans_cd が取れなかっただけの場合は、アプリで引き継ぎ設定を開くと表示されます")
        return f"❌ 新規発行失敗{partial}\n```\n" + "\n".join(errors)[:1400] + "\n```"

    embed = discord.Embed(title="🆕 新規アカウント発行完了", color=0x00C851)
    embed.add_field(name="login_id", value=f"`{full['login_id']}`", inline=True)
    embed.add_field(name="プレイヤー名", value=full["user_name"], inline=True)
    embed.add_field(name="端末プロファイル", value=full["device_name"], inline=True)
    embed.add_field(name="🔑 引き継ぎコード (trans_cd)",
                     value=f"`{full['trans_cd']}`", inline=False)
    embed.add_field(name="🔐 引き継ぎパスワード",
                     value=f"`{full['trans_password']}`", inline=False)
    embed.set_footer(text="この情報は絶対に他人に教えないでください")
    try:
        await user.send(embed=embed)
        dm_note = "引き継ぎ情報を DM に送信"
    except discord.HTTPException:
        dm_note = "DM 送信失敗 (DM オフの可能性)"

    return (f"✅ 新規発行完了\n"
            f"login_id = `{full['login_id']}`\n{dm_note}")


def _stone_cred_file(login_id: str, trans_cd: str,
                     trans_password: str) -> discord.File:
    """石垢の引き継ぎ情報を txt (引き継ぎコード:パスワード) にする。"""
    body = f"{trans_cd}:{trans_password}\n"
    return discord.File(io.BytesIO(body.encode("utf-8")),
                        filename=f"石垢_{login_id}.txt")


def _stone_takeout_file(accounts: list[Account]) -> discord.File:
    """取り出し用 txt (1行1アカウント: 引き継ぎコード:パスワード:エナジー)。"""
    body = "".join(
        f"{a.trans_cd}:{a.trans_password}:{int(a.stone_energy or 0)}\n"
        for a in accounts)
    return discord.File(io.BytesIO(body.encode("utf-8")),
                        filename="石垢_取り出し.txt")


def _stone_ready_accounts(uid: int) -> list[Account]:
    """取り出し可能な完成済み石垢 (stone_ready + 引き継ぎ情報あり) を返す。"""
    return [a for a in bot.store.list(uid)
            if getattr(a, "stone_ready", False)
            and a.trans_cd and a.trans_password]


async def _issue_energy_account(
        user: discord.abc.User,
        signup_gate: asyncio.Semaphore | None = None
) -> tuple[VroadStatus | None, str]:
    """新規発行 → そのまま Vロード全難易度を回し切る (石垢)。

    エナジーは試合に勝つたびプレゼントBOX に届く (初回勝利報酬 5/勝)。
    ★1〜★8 の全試合を消化し終わったらプレゼントを一括受取して
    完了し、結果を引き継ぎ情報と一緒に DM する。
    成功時は (VroadStatus, 開始メッセージ)、失敗時は (None, エラー文) を返す。
    """
    from account_creator import create_full_account

    if signup_gate is not None:
        async with signup_gate:
            full = await create_full_account()
    else:
        async with bot.signup_lock:
            full = await create_full_account()

    if not full.get("ok"):
        errors = full.get("errors", [])
        partial = ""
        if full.get("login_id"):
            partial = f"\n発行済み login_id = `{full['login_id']}`"
        return None, (f"❌ エナジー垢の発行失敗{partial}\n```\n"
                      + "\n".join(errors)[:1400] + "\n```")

    acc = Account(
        discord_user_id=user.id,
        login_id=full["login_id"], token=full["token"],
        device_unique_id=full["device_unique_id"],
        user_agent=full.get("user_agent", ""), device_name=full.get("device_name", ""),
        note="石垢 (★8まで)",
        farm_clear=True,
        # 引き継ぎ情報は完成時に DM せず、パネルの「取り出し」で
        # 取り出すためにストアに保存する (AES-GCM で暗号化して保存)。
        trans_cd=full.get("trans_cd") or "",
        trans_password=full.get("trans_password") or "",
    )
    bot.store.add(acc)

    def _cred_file() -> discord.File:
        # 引き継ぎ情報は開始時には送らず、完成時に txt で DM する
        return _stone_cred_file(acc.login_id, full["trans_cd"],
                                full["trans_password"])

    status = VroadStatus(account=acc, store=bot.store)
    state = {"done": False}

    async def on_event(kind: str, payload: dict[str, Any]) -> None:
        if kind == "farm_done":
            state["done"] = True
            # イベント全クリア (野球盤) はランナー側で Vロード完了後に
            # 済ませてある (payload["yakyuban"])。
            # 完成したアカウントは即 DM せず、パネルの「取り出し」で
            # 取り出せるようストアに残す (引き継ぎ情報は Account に保存済み)。
            acc.stone_ready = True
            acc.stone_energy = int(payload.get("energy") or 0)
            bot.store.update(acc)
            log.info("[石垢完成] login_id=%s 取り出し可能 (エナジー %s, 野球盤 %s, シナリオ %s)",
                     acc.login_id, payload.get("energy"),
                     payload.get("yakyuban"), payload.get("scenarioplay"))
        elif kind == "session_end" and not state["done"]:
            s = status.stats
            try:
                await user.send(
                    f"⚠️ 石垢ファーム 停止\n"
                    f"login_id = `{acc.login_id}`\n"
                    f"理由: {s.stopped_reason or '不明'}\n"
                    f"到達エナジー: {s.energy_total}"
                    f" (残高 {s.last_energy or 0} + 未受取ギフト {s.gift_energy})\n"
                    f"アカウントは登録したままにしてあります (再開・手動対応が可能)。\n"
                    f"引き継ぎ情報は添付の txt (引き継ぎコード:パスワード) です。",
                    file=_cred_file())
            except discord.HTTPException:
                pass

    status.on_event = on_event
    runner = VroadRunner(status)

    async def _run_farm() -> None:
        # 並列数 (/周回設定) の上限まで同時に周回する。空き待ちの間は
        # 進行状況に試合数 0 で表示される。
        async with bot.farm_sem:
            await runner.run()

    status.task = asyncio.create_task(_run_farm(), name=f"energy-{acc.login_id}")
    bot.set_status(user.id, acc.login_id, status)

    return status, (f"⚡ 石垢の発行＆ファーム開始\n"
                    f"login_id = `{full['login_id']}` ★8まで全難易度を自動で回します\n"
                    f"引き継ぎ情報は完成時に DM しません。パネルの 📤 取り出しボタンで取り出してください")


class StoneRetrieveModal(discord.ui.Modal):
    """取り出し数の指定モーダル。完成済み (stone_ready) の石垢を指定数だけ
    取り出し、引継ぎコード:パスワード:エナジー の形で txt にして DM に送る。
    取り出したアカウントはストアから削除する。"""

    def __init__(self, ready_count: int):
        super().__init__(title=f"📤 完成した石垢を取り出す (在庫: {ready_count}件)")
        self.ready_count = ready_count
        self.count = discord.ui.TextInput(
            label=f"取り出す数 (在庫 {ready_count}件)",
            placeholder=f"1〜{ready_count} の数字",
            default="1",
            required=True,
            max_length=3)
        self.add_item(self.count)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            n = int(str(self.count.value).strip())
        except ValueError:
            n = 0
        if n < 1:
            await interaction.response.send_message(
                "❌ 取り出す数は 1 以上の数字で入力してください", ephemeral=True)
            return
        # 送信直前に在庫を取り直す (モーダル表示後に完成した分も拾う)
        ready = _stone_ready_accounts(interaction.user.id)
        log.info("[取り出し] user=%s 要求=%d 在庫=%d",
                 interaction.user.id, n, len(ready))
        if not ready:
            await interaction.response.send_message(
                "取り出し可能な完成済みアカウントはありません"
                " (Vロード ★8 まで完了したものがここに出ます)", ephemeral=True)
            return
        take = ready[:n]
        for a in take:
            bot.store.remove(interaction.user.id, a.login_id)
        # txt は DM に送る (DM が閉じている場合は ephemeral に添付する)
        dm_ok = False
        try:
            await interaction.user.send(
                f"📤 石垢の取り出し ({len(take)}件)\n"
                f"在庫 {len(ready)}件のうち {len(take)}件を取り出しました。",
                file=_stone_takeout_file(take))
            dm_ok = True
        except discord.HTTPException:
            dm_ok = False
        note = (f"📤 取り出し完了 ({len(take)}件)\n"
                f"在庫 {len(ready)}件のうち {len(take)}件を取り出しました。")
        if len(take) < n:
            note += (f"\n(在庫が {len(ready)} 件しかなかったため、"
                     f"{len(take)} 件だけ取り出しました)")
        if dm_ok:
            note += "\ntxt は DM に送りました。"
            await interaction.response.send_message(note, ephemeral=True)
        else:
            note += "\n(DM が送れなかったため、ここに txt を添付します)"
            await interaction.response.send_message(
                note, file=_stone_takeout_file(take), ephemeral=True)


async def _issue_energy_accounts_bulk(
        user: discord.abc.User, n: int = 5
) -> tuple[str, list[VroadStatus]]:
    """石垢を n 個まとめて発行し、全アカウントのファームを並行して回す。

    発行 (サインアップ) の同時実行数と、ファームの同時周回数はどちらも
    並列数 (/周回設定、既定 3) に従う。ファームはアカウントごとに
    独立タスクで並行実行される (実機検証済み: 2 アカウント同時でも
    1 試合の速度は落ちない)。
    (要約文, 各アカウントの VroadStatus) を返す。
    """
    gate = asyncio.Semaphore(_pacing.get_parallel())
    results = await asyncio.gather(
        *[_issue_energy_account(user, signup_gate=gate) for _ in range(n)],
        return_exceptions=True)
    lines: list[str] = []
    ok = 0
    statuses: list[VroadStatus] = []
    for r in results:
        if isinstance(r, Exception):
            lines.append(f"❌ 発行失敗 ({r})")
        elif isinstance(r, tuple):
            st, msg = r
            if st is not None:
                ok += 1
                statuses.append(st)
                parts = msg.splitlines()
                lines.append("✅ " + (parts[1] if len(parts) > 1 else "開始"))
            else:
                lines.append(msg.splitlines()[0])
        else:
            lines.append(str(r).splitlines()[0])
    summary = (f"⚡ 石垢 ×{n} 一括発行: {ok} 件開始しました\n"
               + "\n".join(lines)
               + f"\n同時に {_pacing.get_parallel()} 個まで並行して ★8 まで回ります"
                 " (並列数は /周回設定 で変更可)。"
                 "完成したアカウントは DM しません。パネルの 📤 取り出しボタンで取り出してください")
    return summary, statuses


async def _stone_loop_worker(user: discord.abc.User) -> None:
    """石垢の無限作成ループ。1バッチ (並列数ぶん) が全て終わるたびに次を作る。

    停止は bot.stone_loop["enabled"] を False にするだけ
    (パネルの 🛑 ボタンか /石垢無限停止)。実行中のバッチは最後まで
    回り、完成した分は取り出しできる。ループタスク自体はキャンセルしない。
    """
    while bot.stone_loop.get("enabled"):
        n = _pacing.get_parallel()
        try:
            summary, statuses = await _issue_energy_accounts_bulk(user, n)
        except Exception as e:
            log.warning("[石垢無限] バッチ作成で例外: %s", e)
            await asyncio.sleep(60)
            continue
        bot.stone_loop["created"] += len(statuses)
        if not statuses:
            # 1件も作れなかったら少し待って再試行
            log.warning("[石垢無限] バッチが 0 件のため 60 秒待機")
            await asyncio.sleep(60)
            continue
        log.info("[石垢無限] バッチ開始 (%d 垢、累計 %d 垢)",
                 len(statuses), bot.stone_loop["created"])
        tasks = [st.task for st in statuses if st.task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not bot.stone_loop.get("enabled"):
            break
        bot.stone_loop["batches"] += 1
        log.info("[石垢無限] バッチ %d 完了 (累計 %d 垢)",
                 bot.stone_loop["batches"], bot.stone_loop["created"])
    log.info("[石垢無限] ループ終了 (バッチ %d 完了、累計 %d 垢)",
             bot.stone_loop.get("batches", 0), bot.stone_loop.get("created", 0))


async def _start_stone_loop(interaction: discord.Interaction) -> None:
    """無限作成を開始する。interaction は defer 済みのこと。"""
    if bot.stone_loop.get("enabled"):
        await interaction.followup.send(
            "🔁 無限作成は既に稼働中です", ephemeral=True)
        return
    bot.stone_loop["enabled"] = True
    bot.stone_loop["user_id"] = interaction.user.id
    bot.stone_loop["batches"] = 0
    bot.stone_loop["created"] = 0
    bot.stone_loop["task"] = asyncio.create_task(
        _stone_loop_worker(interaction.user), name="stone-loop")
    await interaction.followup.send(
        f"🔁 無限作成を開始しました (並列 {_pacing.get_parallel()} 垢ずつ)\n"
        "1バッチが全て終わるたびに次のバッチを自動で作ります。\n"
        "止めるときはパネルの 🛑 ボタンか /石垢無限停止 です。\n"
        "※ 停止しても実行中のバッチは最後まで回ります。"
        "完成した分は 📤 取り出しボタンで取り出せます。", ephemeral=True)


async def _stop_stone_loop(interaction: discord.Interaction) -> None:
    """無限作成を停止する。interaction は defer 済みのこと。"""
    if not bot.stone_loop.get("enabled"):
        await interaction.followup.send(
            "無限作成は稼働していません", ephemeral=True)
        return
    bot.stone_loop["enabled"] = False
    # ループタスク自体は現在のバッチが終わるまで待つ (キャンセルしない)
    await interaction.followup.send(
        "🛑 無限作成を停止しました (次のバッチは作りません)。\n"
        "実行中のバッチは最後まで回り、完成した分は取り出しできます。",
        ephemeral=True)


@bot.tree.command(name="石垢無限停止",
                  description="(管理者) 石垢の無限作成を停止 (次のバッチを作らない)")
@app_commands.default_permissions(administrator=True)
async def psp_stone_loop_stop(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    await interaction.response.defer(ephemeral=True)
    await _stop_stone_loop(interaction)


@bot.tree.command(name="新規発行",
                  description="(管理者) 新規アカウント作成 → 引き継ぎコード/パスワードを DM")
@app_commands.default_permissions(administrator=True)
async def psp_create(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    await interaction.response.defer(ephemeral=True)
    result = await _issue_new_account(interaction.user)
    await interaction.followup.send(result, ephemeral=True)


@bot.tree.command(name="石垢作成",
                  description="(管理者) 石垢を並列数ぶん作成 → 全難易度 (★1〜★8) を並行で回し切る (完了はDM)")
@app_commands.default_permissions(administrator=True)
async def psp_energy_create(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    await interaction.response.defer(ephemeral=True)
    result, _ = await _issue_energy_accounts_bulk(
        interaction.user, _pacing.get_parallel())
    await interaction.followup.send(result, ephemeral=True)


class IssuePanel(discord.ui.View):
    """新規発行パネル。ボタンを押すと管理者だけが発行できる。"""

    def __init__(self):
        super().__init__(timeout=None)
        btn = discord.ui.Button(label="🆕 新規アカウントを発行",
                                style=discord.ButtonStyle.primary,
                                custom_id="issue_create")
        btn.callback = self._on_issue
        self.add_item(btn)
        btn2 = discord.ui.Button(label="⚡ 石垢を発行 (★8まで自動で回す)",
                                 style=discord.ButtonStyle.success,
                                 custom_id="issue_energy_create")
        btn2.callback = self._on_issue_energy
        self.add_item(btn2)

    async def _on_issue(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "❌ 管理者権限が必要です", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        result = await _issue_new_account(interaction.user)
        await interaction.followup.send(result, ephemeral=True)

    async def _on_issue_energy(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "❌ 管理者権限が必要です", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        result, _ = await _issue_energy_accounts_bulk(
            interaction.user, _pacing.get_parallel())
        await interaction.followup.send(result, ephemeral=True)


class StonePanel(discord.ui.View):
    """石垢パネル。ボタンを押すと管理者だけが石垢を作成できる。"""

    def __init__(self):
        super().__init__(timeout=None)
        btn = discord.ui.Button(label="⚡ 石垢を作成 (並列数ぶん・★8＋イベント全クリアまで回す)",
                                style=discord.ButtonStyle.success,
                                custom_id="stone_create")
        btn.callback = self._on_stone
        self.add_item(btn)
        status_btn = discord.ui.Button(label="📊 進行状況",
                                       style=discord.ButtonStyle.secondary,
                                       custom_id="stone_status")
        status_btn.callback = _on_panel_status
        self.add_item(status_btn)
        take_btn = discord.ui.Button(label="📤 取り出し",
                                     style=discord.ButtonStyle.primary,
                                     custom_id="stone_retrieve")
        take_btn.callback = self._on_retrieve
        self.add_item(take_btn)
        loop_btn = discord.ui.Button(label="🔁 無限作成",
                                     style=discord.ButtonStyle.success,
                                     custom_id="stone_loop_start")
        loop_btn.callback = self._on_loop_start
        self.add_item(loop_btn)
        loop_stop_btn = discord.ui.Button(label="🛑 無限作成を停止",
                                          style=discord.ButtonStyle.danger,
                                          custom_id="stone_loop_stop")
        loop_stop_btn.callback = self._on_loop_stop
        self.add_item(loop_stop_btn)

    async def _on_loop_start(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "❌ 管理者権限が必要です", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await _start_stone_loop(interaction)

    async def _on_loop_stop(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "❌ 管理者権限が必要です", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await _stop_stone_loop(interaction)

    async def _on_stone(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "❌ 管理者権限が必要です", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        result, _ = await _issue_energy_accounts_bulk(
            interaction.user, _pacing.get_parallel())
        await interaction.followup.send(result, ephemeral=True)

    async def _on_retrieve(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "❌ 管理者権限が必要です", ephemeral=True)
            return
        ready = _stone_ready_accounts(interaction.user.id)
        if not ready:
            await interaction.response.send_message(
                "取り出し可能な完成済みアカウントはありません"
                " (Vロード ★8 まで完了したものがここに出ます)", ephemeral=True)
            return
        await interaction.response.send_modal(StoneRetrieveModal(len(ready)))


@bot.tree.command(name="発行パネル",
                  description="(管理者) 新規発行パネルを設置")
@app_commands.default_permissions(administrator=True)
async def psp_issue_panel(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    embed = discord.Embed(
        title="🆕 新規アカウント発行パネル",
        description=("ボタンを押すと新規アカウントを発行し、"
                     "引き継ぎコード / パスワードを **あなたの DM** に送ります。\n"
                     "⚡ ボタンは石垢を並列数ぶん発行してそのまま Vロードを並行で回し、"
                     "★8まで全難易度を回し切ったらプレゼントを一括受取して完了します。\n"
                     "発行できるのはサーバー管理者だけです。"),
        color=0x5865F2)
    await interaction.channel.send(embed=embed, view=IssuePanel())
    await interaction.response.send_message("発行パネルを設置した", ephemeral=True)


@bot.tree.command(name="石垢パネル",
                  description="(管理者) 石垢作成パネルを設置")
@app_commands.default_permissions(administrator=True)
async def psp_stone_panel(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    embed = discord.Embed(
        title="⚡ 石垢作成パネル",
        description=("ボタンを押すと石垢 (エナジー垢) を **並列数ぶん** 新規作成します。\n"
                     "作成したアカウントはそのまま Vロード全難易度 (★1〜★8) ＋ イベント全クリアを並行で回します。\n"
                     "引き継ぎ情報は完成時に DM しません。📤 取り出しボタンで、完成したアカウントを\n"
                     "指定した数だけ取り出せます (引継ぎコード:パスワード:エナジー の形で txt 添付、取り出した分は削除されます)。\n"
                     "📊 進行状況ボタンでは、自分の稼働中の進み具合 (エナジー到達度など) が"
                     "自分にだけ見える形で確認できます。\n"
                     "🔁 無限作成ボタンで、1バッチ (並列数ぶん) が終わるたびに次のバッチを自動で作り続けます。\n"
                     "🛑 ボタンか /石垢無限停止 で止められます (実行中のバッチは最後まで回ります)。\n"
                     "作成できるのはサーバー管理者だけです。"),
        color=0x57F287)
    await interaction.channel.send(embed=embed, view=StonePanel())
    await interaction.response.send_message("石垢パネルを設置した", ephemeral=True)


@bot.tree.command(name="料金確認",
                  description="(管理者) 現在の料金を表示")
@app_commands.default_permissions(administrator=True)
async def psp_price_show(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    s = _prices.summary()
    await interaction.response.send_message(
        f"現在の料金\n"
        f"★1〜★8 各1回 日本一: **{s['rank']:,}円**\n"
        f"★M: **10周ごと {s['per_10_laps']:,}円** (20周={s['per_10_laps'] * 2:,}円 / 30周={s['per_10_laps'] * 3:,}円)\n"
        f"⚾ 野球盤 全クリ: **{_price_event_yakyuban():,}円**\n"
        f"📖 シナリオ 全クリ: **{_price_event_scenario():,}円**",
        ephemeral=True)


@bot.tree.command(name="料金変更",
                  description="(管理者) 料金を変更 (再起動不要。パネルは設置し直すと新表示)")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(rank="★1〜★8 各1回 日本一 の料金 (円)",
                       per_10="★M 10周ごとの料金 (円)",
                       product_key="拡張カタログの商品キー (任意)",
                       product_price="拡張カタログ商品の料金 (円)")
async def psp_price_change(interaction: discord.Interaction,
                           rank: int | None = None,
                           per_10: int | None = None,
                           product_key: str | None = None,
                           product_price: int | None = None) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    changed: list[str] = []
    try:
        if rank is not None or per_10 is not None:
            s = _prices.set_main_prices(rank=rank, per_10_laps=per_10)
            changed.append(f"★1〜★8={s['rank']:,}円 / ★M 10周ごと={s['per_10_laps']:,}円")
        if product_key is not None and product_price is not None:
            from extensions.catalog import find as find_product
            if find_product(product_key) is None:
                await interaction.response.send_message(
                    f"❌ 商品キー `{product_key}` が拡張カタログにありません", ephemeral=True)
                return
            _prices.set_product_price(product_key, product_price)
            changed.append(f"拡張商品 {product_key}={product_price:,}円")
    except ValueError as e:
        await interaction.response.send_message(f"❌ {e}", ephemeral=True)
        return
    if not changed:
        await interaction.response.send_message(
            "変更する項目を指定してね (rank / per_10 / product_key+product_price)",
            ephemeral=True)
        return
    await interaction.response.send_message(
        "✅ 料金を変更しました: " + " / ".join(changed) +
        "\n料金計算は即反映されます。パネルの表示は /販売パネル を設置し直すと新しい金額になります",
        ephemeral=True)


@bot.tree.command(name="周回確認",
                  description="(管理者) 現在の周回設定 (ペース・並列数) を表示")
@app_commands.default_permissions(administrator=True)
async def psp_pace_show(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    await interaction.response.send_message(
        "現在の周回設定\n" + _pacing.summary_text(), ephemeral=True)


@bot.tree.command(name="周回設定",
                  description="(管理者) ペース・並列数を変更 (再起動不要・稼働中にも反映)")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(
    match_min="試合時間の最小 (秒)",
    match_max="試合時間の最大 (秒)",
    inter_min="試合間の最小 (秒)",
    inter_max="試合間の最大 (秒)",
    break_every="長休憩の間隔 (試合数。0=長休憩なし)",
    break_min="長休憩の最小 (秒)",
    break_max="長休憩の最大 (秒)",
    rpc_min="API間隔の最小 (秒)。API を呼ぶたびに挟む待機",
    rpc_max="API間隔の最大 (秒)",
    parallel="並列数 (石垢を同時に周回する数。1〜100)")
@app_commands.rename(match_min="試合時間_最小", match_max="試合時間_最大",
                     inter_min="試合間_最小", inter_max="試合間_最大",
                     break_every="長休憩_間隔",
                     break_min="長休憩_最小", break_max="長休憩_最大",
                     rpc_min="api間隔_最小", rpc_max="api間隔_最大",
                     parallel="並列数")
async def psp_pace_change(interaction: discord.Interaction,
                          match_min: float | None = None,
                          match_max: float | None = None,
                          inter_min: float | None = None,
                          inter_max: float | None = None,
                          break_every: int | None = None,
                          break_min: float | None = None,
                          break_max: float | None = None,
                          rpc_min: float | None = None,
                          rpc_max: float | None = None,
                          parallel: int | None = None) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    try:
        _pacing.set_pacing(
            match_dur_min=match_min, match_dur_max=match_max,
            inter_match_min=inter_min, inter_match_max=inter_max,
            long_break_every=break_every,
            long_break_min=break_min, long_break_max=break_max,
            min_rpc_gap=rpc_min, max_rpc_gap=rpc_max,
            parallel=parallel)
    except ValueError as e:
        await interaction.response.send_message(f"❌ {e}", ephemeral=True)
        return
    bot.refresh_farm_sem()
    await interaction.response.send_message(
        "✅ 周回設定を変更しました (ペースは稼働中にも次の待機から反映、"
        "並列数は次に開始するファームから反映)\n"
        + _pacing.summary_text(), ephemeral=True)


@tasks.loop(hours=6)
async def version_check_loop() -> None:
    """バージョン追従: ストア最新版を 6 時間ごとに確認し、自動適用する。"""
    import version_watch
    try:
        r = await asyncio.to_thread(version_watch.check)
    except Exception:
        log.exception("version check failed")
        return
    if r.get("error"):
        log.warning("version check: %s", r["error"])
        return
    if r.get("update_available"):
        log.warning("app version %s -> %s (%s, applied=%s, app_key要確認=%s)",
                    r.get("current"), r.get("latest"), r.get("source"),
                    r.get("applied"), r.get("app_key_may_be_stale"))
        try:
            app_info = await bot.application_info()
            if app_info and app_info.owner:
                await app_info.owner.send(
                    f"⚠ プロスピA 新バージョン検出: {r.get('latest')}\n"
                    f"Bot の app_version は{'自動適用済み' if r.get('applied') else '未適用'}。"
                    f"app_key が変わっている場合は実機を mitm フィード経由で一度起動してください。")
        except Exception:
            pass
    else:
        log.info("version check: current=%s latest=%s (最新)", r.get("current"), r.get("latest"))


@bot.tree.command(name="バージョン確認",
                  description="(管理者) ストア最新版と Bot の app_version を比較・追従")
@app_commands.default_permissions(administrator=True)
async def psp_version(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    import version_watch
    await interaction.response.defer(ephemeral=True)
    r = await asyncio.to_thread(version_watch.check)
    if r.get("error"):
        await interaction.followup.send(f"⚠ ストア取得失敗: {r['error']}", ephemeral=True)
        return
    if r.get("update_available"):
        msg = (f"🆕 新バージョン **{r['latest']}** を検出 ({r['source']})\n"
               f"app_version は {'**自動適用済み**' if r['applied'] else '未適用 (PSP_AUTO_VERSION_UPDATE=0)'}\n"
               f"app_key が変わっていたら実機を mitm フィード経由で一度起動してね")
    else:
        msg = f"✅ 最新です (Bot: {r['current']} / ストア: {r['latest']})"
    await interaction.followup.send(msg, ephemeral=True)


@bot.tree.command(name="d9val確認",
                  description="(管理者) d9-val の鮮度と動的設定の状態を表示")
@app_commands.default_permissions(administrator=True)
async def psp_d9_status(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    import d9val, live_config
    s = live_config.status_summary()
    age = live_config.d9_age_seconds()
    age_txt = "未取得" if age is None else f"{int(age // 3600)}時間{int(age % 3600 // 60)}分前"
    await interaction.response.send_message(
        f"d9-val (全体): {s['d9_global'] or '未設定'} / 最終更新 {age_txt}"
        f" / 鮮度 {'⚠ 古い可能性' if d9val.is_stale() else 'OK'}\n"
        f"アカウント別: {s['d9_accounts']} 件\n"
        f"app_version 上書き: {s['app_version_override'] or 'なし (既定値)'}"
        f" / app_key 上書き: {s['app_key_override'] or 'なし'}\n"
        f"ストア最新: {s['store_latest'] or '未チェック'}",
        ephemeral=True)


@bot.tree.command(name="d9val更新",
                  description="(管理者) d9-val を手動で差し替える (再起動不要で即反映)")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(value="新しい d9-val の文字列", login_id="対象アカウント (省略時は全体)")
async def psp_d9_update(interaction: discord.Interaction, value: str,
                        login_id: str | None = None) -> None:
    if not _is_admin(interaction):
        await _send_or_dm(interaction, "❌ 管理者権限が必要です")
        return
    import live_config
    live_config.set_d9_val(value.strip(), login_id=login_id or None,
                           source="discord-command")
    # 保存済みアカウントにも同期しておく (表示・互換用。実解決は live_config 優先)
    if login_id:
        for uid, accs in list(bot.store._data.items()):
            for a in accs:
                if a.login_id == login_id:
                    a.d9_val = value.strip()
        bot.store._save()
    await interaction.response.send_message(
        f"✅ d9-val を更新しました ({'対象: ' + login_id if login_id else '全体'})。"
        f"次のリクエストから反映されます", ephemeral=True)


@tasks.loop(minutes=10)
async def daily_reset_loop() -> None:
    now = time.time()
    for uid, accs in list(bot.store._data.items()):
        touched = False
        for a in accs:
            if now - a.daily_reset_ts > 24 * 3600:
                a.daily_count = 0
                a.daily_reset_ts = now
                touched = True
        if touched:
            bot.store._save()


@bot.event
async def on_ready() -> None:
    log.info("ready as %s", bot.user)
    if not daily_reset_loop.is_running():
        daily_reset_loop.start()
    if not version_check_loop.is_running():
        version_check_loop.start()


def main() -> None:
    if not TOKEN:
        print("DISCORD_TOKEN を .env に入れてください (.env.example を参考に)")
        return
    bot.run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
