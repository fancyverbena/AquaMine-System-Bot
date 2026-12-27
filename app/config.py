"""環境変数とパスの定義。

v2 では設定・XP・チケットをすべて単一の SQLite DB (data/bot.db) に保存する。
JSON の設定ファイルはルール本文 (config/rules.json) のみ。
"""
import os

from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")

def parse_guild_ids(raw_ids: str | None, raw_id: str | None) -> list[int]:
    """GUILD_IDS と GUILD_ID (従来互換) からギルドID一覧を作る。

    どちらもカンマ区切りで複数指定できる。GUILD_IDS の要素を先に、
    GUILD_ID の要素を後に並べ、重複は除去して出現順を保つ。
    空要素は無視し、数字でない要素は警告を出してスキップする (例外は投げない)。
    """
    guild_ids: list[int] = []
    seen: set[int] = set()

    def add(raw: str, source: str) -> None:
        value = raw.strip()
        if not value:
            return
        try:
            guild_id = int(value)
        except ValueError:
            print(f"⚠️ {source} の値 '{value}' は数字ではないため無視します。")
            return
        if guild_id not in seen:
            seen.add(guild_id)
            guild_ids.append(guild_id)

    if raw_ids:
        for part in raw_ids.split(","):
            add(part, "GUILD_IDS")
    if raw_id:
        for part in raw_id.split(","):
            add(part, "GUILD_ID")
    return guild_ids


# 大文字キーを優先し、小文字キーも受け付ける
_guild_ids_raw = os.getenv("GUILD_IDS") or os.getenv("guild_ids")
_guild_id_raw = os.getenv("GUILD_ID") or os.getenv("guild_id")

# GUILD_IDS / GUILD_ID のどちらかが設定されているか。
# 設定されているのに有効なIDが1つもない場合は設定ミスとして扱い、
# グローバル同期へのフォールバックはしない (bot.py 側で判定する)。
GUILD_SYNC_CONFIGURED = bool(
    (_guild_ids_raw and _guild_ids_raw.strip())
    or (_guild_id_raw and _guild_id_raw.strip())
)

GUILD_IDS = parse_guild_ids(_guild_ids_raw, _guild_id_raw)
# 従来互換: 単一のギルドID (先頭) または None
GUILD_ID = GUILD_IDS[0] if GUILD_IDS else None

DATA_DIR = "data"
DB_PATH = os.path.join(DATA_DIR, "bot.db")
RULES_PATH = os.path.join("config", "rules.json")
TRANSCRIPT_DIR = os.path.join(DATA_DIR, "transcripts")
