"""
PayPay連携（paypaython ラッパー）

旧 paypayu.py（Web API・毎回ログイン方式）からの変更点:
- paypaython（モバイルAPI）を使用する
- ログインは「パスワード認証 → OTLリンク認証」の2段階
- パスワードは保存しない。access_token / refresh_token のみを保存する
  （access_token は約90日有効、期限切れ時は refresh_token で自動更新する）
- paypaython は同期ライブラリ（requests）のため、asyncio.to_thread で実行する
"""
import asyncio
import json
import os

from paypaython import PayPay, PayPayError, PayPayLoginError, PayPayNetWorkError

PAYPAY_DATA_FILE = "paypay_data.json"


class SellerPayPayError(Exception):
    """購入者・販売者へそのまま表示できる文面を持つエラー"""


def load_paypay_data():
    if os.path.exists(PAYPAY_DATA_FILE):
        try:
            with open(PAYPAY_DATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError:
            return {}
    return {}


def save_paypay_data(data):
    with open(PAYPAY_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)


def error_message(exc: Exception) -> str:
    """paypaython の例外から、ユーザー向けの説明文を取り出す"""
    if isinstance(exc, PayPayNetWorkError):
        return "PayPayに接続できませんでした（日本国外からの接続はできません）。"
    if isinstance(exc, PayPayLoginError):
        resp = exc.args[0] if exc.args else None
        if isinstance(resp, dict):
            err = resp.get("error") or {}
            disp = err.get("displayErrorResponse") or {}
            desc = disp.get("description") or disp.get("title")
            if desc:
                return str(desc)
            code = (resp.get("header") or {}).get("resultCode")
            if code:
                return f"PayPayログインエラー（{code}）"
        elif resp:
            return str(resp)
        return "PayPayログインに失敗しました。"
    if isinstance(exc, PayPayError):
        resp = exc.args[0] if exc.args else None
        if isinstance(resp, dict):
            err = resp.get("error") or {}
            disp = err.get("displayErrorResponse") or {}
            desc = disp.get("description") or disp.get("title")
            if desc:
                return str(desc)
            code = (resp.get("header") or {}).get("resultCode")
            if code:
                return f"PayPayエラー（{code}）"
        elif resp:
            return str(resp)
        return "PayPayの処理に失敗しました。"
    return str(exc)


def build_client(record: dict) -> PayPay:
    """保存済みトークンから PayPay クライアントを復元する"""
    client = PayPay(
        access_token=record.get("access_token"),
        device_uuid=record.get("device_uuid"),
        client_uuid=record.get("client_uuid"),
    )
    client.refresh_token = record.get("refresh_token")
    return client


def _save_tokens(owner_id: str, client: PayPay):
    """トークンが更新されていたら保存し直す"""
    data = load_paypay_data()
    record = data.get(owner_id)
    if not record:
        return
    if record.get("access_token") != client.access_token or record.get("refresh_token") != client.refresh_token:
        record["access_token"] = client.access_token
        record["refresh_token"] = client.refresh_token
        data[owner_id] = record
        save_paypay_data(data)


async def _refresh(owner_id: str, record: dict, client: PayPay) -> PayPay:
    """refresh_token でトークンを更新し、新しいクライアントを返す"""
    refresh_token = record.get("refresh_token")
    if not refresh_token:
        raise SellerPayPayError("販売者のPayPayログインが切れています。販売者は /paypayログイン で再ログインしてください。")
    try:
        await asyncio.to_thread(client.token_refresh, refresh_token)
    except Exception:
        raise SellerPayPayError("販売者のPayPayログインが切れています。販売者は /paypayログイン で再ログインしてください。")
    _save_tokens(owner_id, client)
    return client


async def start_login(phone: str, password: str) -> PayPay:
    """
    ログイン第1段階: パスワード認証を行い、OTL（ワンタイムリンク）認証を開始する。
    戻り値のインスタンスは第2段階（complete_login）まで保持すること。
    """
    return await asyncio.to_thread(PayPay, phone, password)


async def complete_login(client: PayPay, otl_url: str) -> dict:
    """
    ログイン第2段階: スマホに届いたOTLリンクで認証を完了し、保存用レコードを返す。
    パスワードはレコードに含めない。
    """
    await asyncio.to_thread(client.login, otl_url)
    return {
        "access_token": client.access_token,
        "refresh_token": client.refresh_token,
        "device_uuid": client.device_uuid,
        "client_uuid": client.client_uuid,
    }


def get_record(owner_id: str):
    return load_paypay_data().get(str(owner_id))


async def check_link(owner_id: str, url: str):
    """
    販売者のトークンで受け取りリンクを確認する。
    戻り値: paypaython の LinkInfo（amount / status / has_password / raw など）
    """
    owner_id = str(owner_id)
    record = get_record(owner_id)
    if not record or not record.get("access_token"):
        raise SellerPayPayError("販売者のPayPayアカウントが設定されていません。販売者にお問い合わせください。")
    client = build_client(record)
    try:
        return await asyncio.to_thread(client.link_check, url)
    except PayPayLoginError:
        client = await _refresh(owner_id, record, client)
        try:
            return await asyncio.to_thread(client.link_check, url)
        except PayPayLoginError:
            raise SellerPayPayError("販売者のPayPayログインが切れています。販売者は /paypayログイン で再ログインしてください。")
    except (PayPayError, PayPayNetWorkError) as e:
        raise SellerPayPayError(error_message(e))


async def receive_link(owner_id: str, url: str, passcode: str = None, raw: dict = None) -> dict:
    """販売者のトークンで受け取りリンクを受け取る"""
    owner_id = str(owner_id)
    record = get_record(owner_id)
    if not record or not record.get("access_token"):
        raise SellerPayPayError("販売者のPayPayアカウントが設定されていません。販売者にお問い合わせください。")
    client = build_client(record)
    try:
        result = await asyncio.to_thread(client.link_receive, url, passcode, raw)
        _save_tokens(owner_id, client)
        return result
    except PayPayLoginError:
        client = await _refresh(owner_id, record, client)
        try:
            result = await asyncio.to_thread(client.link_receive, url, passcode, raw)
            _save_tokens(owner_id, client)
            return result
        except PayPayLoginError:
            raise SellerPayPayError("販売者のPayPayログインが切れています。販売者は /paypayログイン で再ログインしてください。")
    except (PayPayError, PayPayNetWorkError) as e:
        raise SellerPayPayError(error_message(e))


async def get_profile(owner_id: str):
    """登録確認用: プロフィールを取得する（トークンの自動更新つき）"""
    owner_id = str(owner_id)
    record = get_record(owner_id)
    if not record or not record.get("access_token"):
        return None
    client = build_client(record)
    try:
        return await asyncio.to_thread(client.get_profile)
    except PayPayLoginError:
        client = await _refresh(owner_id, record, client)
        return await asyncio.to_thread(client.get_profile)
