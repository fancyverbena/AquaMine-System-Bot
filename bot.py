"""AquaMine System Bot v2 — エントリーポイント。

構成:
  app/   共通基盤 (設定, DB, UI, 権限チェック)
  cogs/  機能ごと (admin, verify, tickets, leveling, automod, roles,
         giveaway, feedback, bump, backup, serverlog, weekly, tempvc,
         stats, help)
データはすべて data/bot.db (SQLite) に保存される。
"""
import discord
from discord import app_commands
from discord.ext import commands

from app import config


class Bot(commands.Bot):
    async def setup_hook(self):
        from cogs.feedback import FeedbackStatusButton, FeedbackVoteButton
        from cogs.giveaway import GiveawayButton
        from cogs.roles import RoleButton
        from cogs.tickets import (
            TicketControlsView,
            TicketPanelView,
            TicketRatingButton,
        )
        from cogs.verify import AgreeView

        # 永続 View (再起動後も既存パネルのボタン/セレクトが効くように)
        self.add_view(AgreeView())
        self.add_view(TicketPanelView())
        self.add_view(TicketControlsView())
        # ロールパネル・抽選・フィードバックのボタンは
        # custom_id に ID を埋め込む動的アイテム
        self.add_dynamic_items(RoleButton)
        self.add_dynamic_items(GiveawayButton)
        self.add_dynamic_items(FeedbackVoteButton)
        self.add_dynamic_items(FeedbackStatusButton)
        self.add_dynamic_items(TicketRatingButton)

        for extension in (
            "cogs.admin",
            "cogs.verify",
            "cogs.tickets",
            "cogs.leveling",
            "cogs.automod",
            "cogs.roles",
            "cogs.giveaway",
            "cogs.feedback",
            "cogs.bump",
            "cogs.backup",
            "cogs.serverlog",
            "cogs.weekly",
            "cogs.tempvc",
            "cogs.stats",
            "cogs.purge",
            "cogs.help",
        ):
            await self.load_extension(extension)

        synced = None
        if config.GUILD_IDS:
            # 指定された各ギルドへ即時同期する。1つ失敗しても他は続行する
            # (Bot がそのサーバーに入っていない場合など)。
            for guild_id in config.GUILD_IDS:
                guild = discord.Object(id=guild_id)
                try:
                    self.tree.copy_global_to(guild=guild)
                    synced = await self.tree.sync(guild=guild)
                except (
                    discord.HTTPException,
                    app_commands.CommandLimitReached,
                ) as error:
                    print(
                        f"⚠️ ギルド {guild_id} へのコマンド同期に失敗しました: {error}"
                    )
                    continue
                print(f"✅ コマンドをギルド {guild_id} に同期しました。")
        elif config.GUILD_SYNC_CONFIGURED:
            # 設定ミスで全サーバーにコマンドが公開される事故を防ぐため、
            # グローバル同期にはフォールバックせず、同期自体を行わない。
            print(
                "⚠️ GUILD_IDS / GUILD_ID に有効なギルドIDがありません。"
                "設定を確認してください。コマンド同期は行いません。"
            )
        else:
            synced = await self.tree.sync()
            print("✅ コマンドをグローバルに同期しました。")
        if synced is not None:
            print(f"📋 登録コマンド: {[cmd.name for cmd in synced]}")
        else:
            print("📋 登録コマンド: 同期されていないため不明です。")


intents = discord.Intents.default()
intents.guilds = True
intents.members = True
# 発言内容の判定 (自動モデレーション / レベリングの重複判定) に必須。
# Developer Portal で MESSAGE CONTENT INTENT を有効化していないとログインできない。
intents.message_content = True

bot = Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    print(f"✅ Bot起動完了: {bot.user} (ID: {bot.user.id})")


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
):
    """アプリコマンド共通のエラーハンドラ。"""
    async def notify(message: str):
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass

    if isinstance(error, app_commands.CommandOnCooldown):
        await notify(
            f"⏳ クールダウン中です。あと {error.retry_after:.0f} 秒待ってください。"
        )
    elif isinstance(error, app_commands.MissingPermissions):
        await notify("⚠️ このコマンドを実行する権限がありません。")
    elif isinstance(error, app_commands.CheckFailure):
        await notify("⚠️ このコマンドはここでは使えないか、権限がありません。")
    else:
        print(f"⚠️ アプリコマンドで予期しないエラー: {type(error).__name__}: {error}")
        await notify("⚠️ エラーが発生しました。時間をおいて再度お試しください。")


if __name__ == "__main__":
    if not config.DISCORD_TOKEN:
        raise ValueError("DISCORD_TOKEN が .env に設定されていません。")
    bot.run(config.DISCORD_TOKEN)
