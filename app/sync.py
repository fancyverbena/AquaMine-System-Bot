"""スラッシュコマンドの同期ロジック。

GUILD_IDS が指定されている場合は各ギルドへ即時同期し、あわせて
旧バージョン時代にグローバル登録されたまま残っているコマンドを削除する
(ギルド同期だけではグローバル登録は上書きされず、全サーバーに
表示され続けてしまうため)。
"""
import discord
from discord import app_commands


async def sync_commands(tree, guild_ids: list[int], configured: bool):
    """コマンドツリーを同期し、最後に成功した同期結果を返す。

    - guild_ids あり: 各ギルドへ copy_global_to + sync した後、
      グローバルコマンドを空にして旧登録を削除する。
      1ギルドの失敗や掃除の失敗は警告のみで、他は続行する。
    - guild_ids なし・configured=True (設定ミス): 何も同期しない。
    - どちらも未設定: グローバル同期する。
    同期できなかった場合は None を返す。
    """
    synced = None
    if guild_ids:
        # 指定された各ギルドへ即時同期する。1つ失敗しても他は続行する
        # (Bot がそのサーバーに入っていない場合など)。
        for guild_id in guild_ids:
            guild = discord.Object(id=guild_id)
            try:
                tree.copy_global_to(guild=guild)
                synced = await tree.sync(guild=guild)
            except (
                discord.HTTPException,
                app_commands.CommandLimitReached,
            ) as error:
                print(
                    f"⚠️ ギルド {guild_id} へのコマンド同期に失敗しました: {error}"
                )
                continue
            print(f"✅ コマンドをギルド {guild_id} に同期しました。")
        # ギルド同期の後にグローバル登録を空にする。copy_global_to の
        # 元になるため順序が重要。再起動時は cog の再読み込みで
        # コマンドが再登録されるので、ここで消しても問題ない。
        try:
            tree.clear_commands(guild=None)
            await tree.sync()
        except (
            discord.HTTPException,
            app_commands.CommandLimitReached,
        ) as error:
            print(f"⚠️ グローバルコマンドの削除に失敗しました: {error}")
        else:
            print("🧹 古いグローバルコマンドを削除しました。")
    elif configured:
        # 設定ミスで全サーバーにコマンドが公開される事故を防ぐため、
        # グローバル同期にはフォールバックせず、同期自体を行わない。
        print(
            "⚠️ GUILD_IDS / GUILD_ID に有効なギルドIDがありません。"
            "設定を確認してください。コマンド同期は行いません。"
        )
    else:
        synced = await tree.sync()
        print("✅ コマンドをグローバルに同期しました。")
    return synced
