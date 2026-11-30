"""アカウント情報の永続化。
JSON 1 枚で済ませる。パスワードや token は AES-GCM で暗号化して保存。
鍵は OS のユーザーディレクトリ下の key.bin に置く (Windows ACL 任せ)。
"""
from __future__ import annotations

import base64
import json
import os
import secrets
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import ACCOUNTS_FILE, DATA_DIR

KEY_FILE = DATA_DIR / "key.bin"


def _load_key() -> bytes:
    if KEY_FILE.exists():
        return KEY_FILE.read_bytes()
    k = AESGCM.generate_key(bit_length=256)
    KEY_FILE.write_bytes(k)
    try:
        os.chmod(KEY_FILE, 0o600)
    except OSError:
        pass
    return k


def _enc(aes: AESGCM, s: str) -> str:
    n = secrets.token_bytes(12)
    c = aes.encrypt(n, s.encode("utf-8"), b"psp-bot")
    return base64.b64encode(n + c).decode("ascii")


def _dec(aes: AESGCM, blob: str) -> str:
    raw = base64.b64decode(blob)
    return aes.decrypt(raw[:12], raw[12:], b"psp-bot").decode("utf-8")


@dataclass
class Account:
    discord_user_id: int
    login_id: str              # psa-userid, 272-876-212 形式
    token: str                 # login.Authorize に渡す認証トークン
    device_unique_id: str      # A02- + 32hex
    d9_val: str = ""           # GameGuard 由来。空なら d9val.resolve_d9_val() が
                               # live_config の最新値 (mitm フィード等) を使う
    difficulty: int = 1
    team_id: int = 4
    priority_serial_id: str = "0"   # Vロードの優先選手。無い場合は "0"
    daily_count: int = 0
    daily_reset_ts: float = 0.0
    note: str = ""
    # BAN 対策: アカウント毎に端末 fingerprint も別にする
    user_agent: str = ""       # 空なら APP.user_agent (全アカ共通既定値)
    device_name: str = ""      # 機種名ログ用
    # エナジー使用 (スタミナ切れ時に自動で回復するか)
    use_energy: bool = False
    # 目標周回数 (0 = 無制限 / rem_cnt=0 まで)
    target_laps: int = 0
    # エナジー貯金モードの目標エナジー (0 = 無効 / 通常代行。
    # >0 のときは Vロードを回し続け、残高+未受取ギフトのエナジーが
    # この値に届いたらプレゼントを一括受取して完了する)
    energy_target: int = 0
    # 石垢モード: True のときは全難易度 (★1〜★8) を回し切り、
    # 消化し終わったらプレゼントを一括受取して完了する
    # (エナジー数値目標では終わらない)
    farm_clear: bool = False
    # 石垢の引き継ぎ情報 (完成時に DM せず、パネルの「取り出し」で
    # 取り出すために保存する。token と同じく AES-GCM で暗号化して保存)
    trans_cd: str = ""
    trans_password: str = ""
    # 石垢が完成済み (Vロード ★1〜★8 を消化し切った) か。
    # True のものだけパネルの「取り出し」で取り出せる。
    stone_ready: bool = False
    # 石垢の完成時エナジー残高 (プレゼント受取後)。取り出し txt に載せる。
    stone_energy: int = 0

    def redacted(self) -> dict[str, Any]:
        d = asdict(self)
        d["token"] = self.token[:4] + "…"
        d["device_unique_id"] = self.device_unique_id[:8] + "…"
        d["trans_cd"] = (self.trans_cd[:4] + "…") if self.trans_cd else ""
        d["trans_password"] = "…" if self.trans_password else ""
        return d


class AccountStore:
    """discord_user_id → list[Account] を 1 ユーザー複数アカウント想定で持つ。"""

    def __init__(self) -> None:
        self._aes = AESGCM(_load_key())
        self._data: dict[str, list[Account]] = {}
        self._load()

    # ----- IO -----
    def _load(self) -> None:
        if not ACCOUNTS_FILE.exists():
            return
        raw = json.loads(ACCOUNTS_FILE.read_text("utf-8"))
        # Account のフィールド名だけ通す (別系統の JSON が混ざっても落ちない)。
        _fields = {f.name for f in fields(Account)}
        for uid, lst in raw.items():
            accs: list[Account] = []
            for enc in lst:
                d = {k: v for k, v in enc.items() if k in _fields}
                d["token"] = _dec(self._aes, enc["token"])
                for k in ("trans_cd", "trans_password"):
                    if d.get(k):
                        d[k] = _dec(self._aes, d[k])
                a = Account(**d)
                accs.append(a)
            self._data[uid] = accs

    def _save(self) -> None:
        out: dict[str, list[dict[str, Any]]] = {}
        for uid, lst in self._data.items():
            out[uid] = []
            for a in lst:
                d = asdict(a)
                d["token"] = _enc(self._aes, a.token)
                for k in ("trans_cd", "trans_password"):
                    if d.get(k):
                        d[k] = _enc(self._aes, d[k])
                out[uid].append(d)
        tmp = ACCOUNTS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(ACCOUNTS_FILE)

    # ----- api -----
    def list(self, uid: int) -> list[Account]:
        return list(self._data.get(str(uid), []))

    def add(self, acc: Account) -> None:
        bucket = self._data.setdefault(str(acc.discord_user_id), [])
        bucket = [a for a in bucket if a.login_id != acc.login_id]
        bucket.append(acc)
        self._data[str(acc.discord_user_id)] = bucket
        self._save()

    def remove(self, uid: int, login_id: str) -> bool:
        bucket = self._data.get(str(uid), [])
        new = [a for a in bucket if a.login_id != login_id]
        if len(new) == len(bucket):
            return False
        self._data[str(uid)] = new
        self._save()
        return True

    def update(self, acc: Account) -> None:
        self.add(acc)

    def get(self, uid: int, login_id: str) -> Account | None:
        for a in self._data.get(str(uid), []):
            if a.login_id == login_id:
                return a
        return None
