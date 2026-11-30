"""メッセージの一括削除 (/purge)。

チャンネルの直近のメッセージをまとめて消すモデレーション用コマンド。
荒らしや個人情報の投稿など、緊急で数件〜数十件を消したい場面を想定する。

仕様:
  - 実行には「メッセージの管理」権限が要る (Bot 側にも同じ権限が要る)
  - 件数は 1〜100。ユーザー指定時は、直近のその件数の中からその人の
    メッセージだけを消す
  - ピン留めされたメッセージは誤削除防止のため常に除外する
  - Discord の仕様上、14日より古いメッセージは一括削除できない
    (purge の内部処理で個別削除に切り替わる場合がある)
  - 結果は実行者にだけ見える (ephemeral) 形で件数を返す
  - 一括削除は監査ログの on_message_delete を発火しないため、
    監査ログ側に削除記録が大量に流れることはない
"""
import discord
from discord import app_commands
from discord.ext import commands

from app.ui import reply_error

MIN_PURGE_COUNT = 1
MAX_PURGE_COUNT = 100


def validate_purge_count(count) -> str:
    """件数の検証。問題なければ None、あればエラーメッセージを返す。"""
    if not isinstance(count, int) or isinstance(count, bool):
        return "件数は整数で指定してください。"
    if count < MIN_PURGE_COUNT or count > MAX_PURGE_COUNT:
        return (
            f"件数は {MIN_PURGE_COUNT}〜{MAX_PURGE_COUNT} の範囲で"
            "指定してください。"
        )
    return None


def make_purge_check(user_id=None):
    """purge に渡す削除対象の判定関数を作る。

    ピン留めは常に対象外。user_id を指定した場合はその人の
    メッセージだけを対象にする。
    """

    def check(message) -> bool:
        if getattr(message, "pinned", False):
            return False
        if user_id is not None and message.author.id != user_id:
            return False
        return True

    return check


class Purge(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="purge", description="直近のメッセージをまとめて削除します"
    )
    @app_commands.describe(
        count="削除する件数（1〜100）",
        user="指定すると、その人のメッセージだけを削除します",
    )
    @app_commands.rename(count="件数", user="ユーザー")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def purge(
        self,
        interaction: discord.Interaction,
        count: app_commands.Range[int, MIN_PURGE_COUNT, MAX_PURGE_COUNT],
        user: discord.Member = None,
    ):
        error = validate_purge_count(count)
        if error is not None:
            await reply_error(interaction, error)
            return
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            await reply_error(
                interaction, "テキストチャンネルでのみ使えます。"
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            deleted = await channel.purge(
                limit=count, check=make_purge_check(user.id if user else None)
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "⚠️ Bot に「メッセージの管理」権限がないため削除できませんでした。",
                ephemeral=True,
            )
            return
        except discord.HTTPException as e:
            await interaction.followup.send(
                f"⚠️ 削除に失敗しました: {e}", ephemeral=True
            )
            return
        target = f"{user.display_name} の" if user else ""
        await interaction.followup.send(
            f"🧹 {target}メッセージを {len(deleted)} 件削除しました"
            "（ピン留めは対象外）。",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(Purge(bot))
