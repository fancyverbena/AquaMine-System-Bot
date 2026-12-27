"""app.sync のコマンド同期ロジックのテスト (stdlib unittest のみ)。

実行: python -m unittest discover -s tests
"""
import contextlib
import io
import os
import sys
import types
import unittest

import discord

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.sync import sync_commands  # noqa: E402


def http_error():
    response = types.SimpleNamespace(status=403, reason="Forbidden")
    return discord.HTTPException(response, "nope")


class FakeCommand:
    def __init__(self, name):
        self.name = name


class FakeTree:
    """copy_global_to / sync / clear_commands の呼び出しを記録するスタブ。"""

    def __init__(self, fail_guilds=(), fail_global=False, global_result=None):
        self.calls = []
        self.fail_guilds = set(fail_guilds)
        self.fail_global = fail_global
        # guild=None の sync (グローバル同期 / 掃除) が返す結果
        self.global_result = (
            [FakeCommand("global-cmd")] if global_result is None else global_result
        )

    def copy_global_to(self, *, guild):
        self.calls.append(("copy_global_to", guild.id))

    def clear_commands(self, *, guild=None):
        self.calls.append(("clear_commands", guild))

    async def sync(self, *, guild=None):
        self.calls.append(("sync", guild.id if guild is not None else None))
        if guild is not None and guild.id in self.fail_guilds:
            raise http_error()
        if guild is None and self.fail_global:
            raise http_error()
        if guild is None:
            return self.global_result
        return [FakeCommand(f"cmd-{guild.id}")]


async def run_sync(tree, guild_ids, configured):
    with contextlib.redirect_stdout(io.StringIO()):
        return await sync_commands(tree, guild_ids, configured)


class TestSyncCommands(unittest.IsolatedAsyncioTestCase):
    async def test_guild_sync_then_clears_global(self):
        tree = FakeTree(global_result=[])
        await run_sync(tree, [111, 222], configured=True)
        self.assertEqual(
            tree.calls,
            [
                ("copy_global_to", 111),
                ("sync", 111),
                ("copy_global_to", 222),
                ("sync", 222),
                ("clear_commands", None),
                ("sync", None),
            ],
        )

    async def test_one_guild_failure_continues_and_cleans_up(self):
        tree = FakeTree(fail_guilds=[111], global_result=[])
        result = await run_sync(tree, [111, 222], configured=True)
        self.assertIn(("sync", 222), tree.calls)
        self.assertIn(("clear_commands", None), tree.calls)
        self.assertIn(("sync", None), tree.calls)
        self.assertEqual([cmd.name for cmd in result], ["cmd-222"])

    async def test_cleanup_failure_is_not_fatal(self):
        tree = FakeTree(fail_global=True)
        result = await run_sync(tree, [111], configured=True)
        self.assertEqual([cmd.name for cmd in result], ["cmd-111"])

    async def test_misconfigured_syncs_nothing(self):
        tree = FakeTree()
        result = await run_sync(tree, [], configured=True)
        self.assertEqual(tree.calls, [])
        self.assertIsNone(result)

    async def test_unconfigured_global_sync_only(self):
        tree = FakeTree()
        result = await run_sync(tree, [], configured=False)
        self.assertEqual(tree.calls, [("sync", None)])
        self.assertEqual([cmd.name for cmd in result], ["global-cmd"])

    async def test_return_value_not_overwritten_by_cleanup(self):
        tree = FakeTree(global_result=[])
        result = await run_sync(tree, [111], configured=True)
        self.assertEqual([cmd.name for cmd in result], ["cmd-111"])


if __name__ == "__main__":
    unittest.main()
