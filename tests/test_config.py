"""app.config のギルドIDパースのテスト (stdlib unittest のみ)。

実行: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import parse_guild_ids  # noqa: E402


class TestParseGuildIds(unittest.TestCase):
    def test_single_guild_id_only(self):
        self.assertEqual(parse_guild_ids(None, "111"), [111])

    def test_multiple_guild_ids(self):
        self.assertEqual(parse_guild_ids("111,222,333", None), [111, 222, 333])

    def test_whitespace_tolerated(self):
        self.assertEqual(
            parse_guild_ids("111, 222 ,333", " 444 "), [111, 222, 333, 444]
        )

    def test_duplicates_removed_order_kept(self):
        self.assertEqual(parse_guild_ids("222,111,222", "111"), [222, 111])

    def test_invalid_entries_skipped(self):
        self.assertEqual(parse_guild_ids("111,abc,222", "xyz"), [111, 222])

    def test_empty_and_none(self):
        self.assertEqual(parse_guild_ids(None, None), [])
        self.assertEqual(parse_guild_ids("", ""), [])
        self.assertEqual(parse_guild_ids(" , ,", None), [])

    def test_both_merged_ids_first(self):
        self.assertEqual(parse_guild_ids("111,222", "333"), [111, 222, 333])

    def test_guild_id_comma_separated(self):
        self.assertEqual(parse_guild_ids(None, "111,222"), [111, 222])

    def test_guild_id_comma_separated_whitespace(self):
        self.assertEqual(parse_guild_ids(None, "111, 222 ,333"), [111, 222, 333])

    def test_both_comma_separated_merged_deduped(self):
        self.assertEqual(
            parse_guild_ids("111,222", "222,333"), [111, 222, 333]
        )

    def test_guild_id_invalid_entries_skipped(self):
        self.assertEqual(parse_guild_ids(None, "111,abc,222"), [111, 222])


if __name__ == "__main__":
    unittest.main()
