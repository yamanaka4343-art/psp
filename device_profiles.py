"""BAN 対策: アカウント毎に端末プロファイルを散らす。

User-Agent は実機キャプチャで `PSA-Android-Pixel 6a-16-bluejay` 形式。
    PSA-Android-<機種>-<Android SDK>-<build name>

実在機種とその bluejay 相当コードネームを揃えて、ランダムに割り当てる。
"""
from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class DeviceProfile:
    model: str          # UI 表示用 (Pixel 6a)
    code: str           # Build.BOARD / codename (bluejay)
    sdk: int            # Android API level (16 = Android 16)
    ua_name: str        # UA に乗る完全名 (Pixel 6a)

    def user_agent(self) -> str:
        return f"PSA-Android-{self.ua_name}-{self.sdk}-{self.code}"


# 実在機種 + Android 14〜16 の組み合わせ
PROFILES: list[DeviceProfile] = [
    # Google Pixel
    DeviceProfile("Pixel 6a",        "bluejay",   16, "Pixel 6a"),
    DeviceProfile("Pixel 7",         "panther",   16, "Pixel 7"),
    DeviceProfile("Pixel 7 Pro",     "cheetah",   16, "Pixel 7 Pro"),
    DeviceProfile("Pixel 7a",        "lynx",      16, "Pixel 7a"),
    DeviceProfile("Pixel 8",         "shiba",     16, "Pixel 8"),
    DeviceProfile("Pixel 8 Pro",     "husky",     16, "Pixel 8 Pro"),
    DeviceProfile("Pixel 8a",        "akita",     16, "Pixel 8a"),
    DeviceProfile("Pixel 9",         "tokay",     16, "Pixel 9"),
    DeviceProfile("Pixel 9 Pro",     "caiman",    16, "Pixel 9 Pro"),
    # Samsung Galaxy
    DeviceProfile("Galaxy S22",      "r0q",       14, "SM-S901N"),
    DeviceProfile("Galaxy S23",      "dm1q",      15, "SM-S911N"),
    DeviceProfile("Galaxy S24",      "e1q",       16, "SM-S921N"),
    DeviceProfile("Galaxy S24 Ultra","e3q",       16, "SM-S928N"),
    DeviceProfile("Galaxy Z Flip5",  "b5q",       15, "SM-F731N"),
    DeviceProfile("Galaxy Z Fold5",  "q5q",       15, "SM-F946N"),
    DeviceProfile("Galaxy A54",      "a54x",      15, "SM-A546N"),
    # Sony Xperia
    DeviceProfile("Xperia 1 V",      "pdx234",    15, "SO-51D"),
    DeviceProfile("Xperia 5 V",      "pdx235",    15, "SO-53D"),
    DeviceProfile("Xperia 10 V",     "sake",      14, "SO-52D"),
    DeviceProfile("Xperia 1 VI",     "pdx244",    16, "SO-51E"),
    # ASUS Zenfone
    DeviceProfile("Zenfone 10",      "weissland", 15, "ASUS_AI2302"),
    # Sharp AQUOS
    DeviceProfile("AQUOS R8",        "SH-52D",    15, "SH-52D"),
    DeviceProfile("AQUOS R8 Pro",    "SH-51D",    15, "SH-51D"),
    DeviceProfile("AQUOS sense8",    "SH-54D",    14, "SH-54D"),
    DeviceProfile("AQUOS wish4",     "SH-52E",    15, "SH-52E"),
    # FCNT arrows
    DeviceProfile("arrows We2",      "F-52E",     15, "F-52E"),
    DeviceProfile("arrows N",        "F-51C",     14, "F-51C"),
    # Motorola
    DeviceProfile("moto g64 5G",     "fogos",     15, "XT2415-1"),
    DeviceProfile("edge 50 Pro",     "duchamp",   15, "XT2403-2"),
    # OPPO / OnePlus
    DeviceProfile("OPPO Reno11 A",   "renoa11",   15, "CPH2603"),
    DeviceProfile("OnePlus 12",      "waffle",    15, "CPH2573"),
]


def pick() -> DeviceProfile:
    return random.choice(PROFILES)


def find_by_ua(ua: str) -> DeviceProfile | None:
    for p in PROFILES:
        if p.user_agent() == ua:
            return p
    return None
