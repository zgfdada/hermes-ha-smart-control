import unittest
from concurrent.futures import ThreadPoolExecutor

from ha_smart.history import History


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.memory = History()
        self.thread = ("owner", "topic")

    def test_three_pairs_newest_first_as_independent_copies(self):
        for i in range(5):
            self.memory.put(self.thread, "a", f"问题{i}", f"回答{i}")
        expected = [dict(turn=i, user=f"问题{5-i}", assistant=f"回答{5-i}") for i in (1, 2, 3)]
        result = self.memory.get(self.thread, "a")
        self.assertEqual(result, expected)
        result[0]["user"] = "外部改动"
        result.clear()
        self.assertEqual(self.memory.get(self.thread, "a"), expected)
        self.assertEqual(History().get(self.thread, "a"), [])

    def test_isolation_and_explicit_clear(self):
        self.memory.put(self.thread, "a", "关书房灯", "已关闭")
        for key in (("other", "topic"), ("owner", "other")):
            self.assertEqual(self.memory.get(key, "a"), [])
        self.memory.clear(self.thread)
        self.memory.clear(self.thread)
        self.assertEqual(self.memory.get(self.thread, "a"), [])

    def test_auth_change_removes_previous_pairs(self):
        self.memory.put(self.thread, "a", "开书房灯", "已打开")
        self.assertEqual(self.memory.get(self.thread, "b"), [])
        self.assertEqual(self.memory.get(self.thread, "a"), [])
        self.memory.put(self.thread, "b", "查灯", "已打开")
        self.memory.put(self.thread, "c", "你好", "你好")
        self.assertEqual(len(self.memory.get(self.thread, "c")), 1)

    def test_incomplete_scope_is_never_shared(self):
        for key in (("", "topic"), ("owner", "")):
            self.memory.put(key, "a", "你好", "你好")
            self.assertEqual(self.memory.get(key, "a"), [])

    def test_invalid_pair_breaks_reference_chain(self):
        for value in ("密码是示例", "验证码 123456", "ＡＰＩ＿ＫＥＹ＝示例", "访问令牌",
                      "Authorization: Bearer demo", "sk-" + "x" * 24,
                      "https://example.org/song", "www.example.org", "电话 123456789",
                      "key=example", "word@example.com", "歌" * 2001, " ", None):
            for user, assistant in ((value, "答"), ("问", value)):
                with self.subTest(user=user, assistant=assistant):
                    self.memory.put(self.thread, "a", "书房灯", "已开")
                    self.memory.put(self.thread, "a", user, assistant)
                    self.assertEqual(self.memory.get(self.thread, "a"), [])

    def test_normal_text_and_boundary_are_preserved(self):
        text = "空调调到 26.5 度，查询 2026 年 12 月 14 日的用电量"
        self.memory.put(self.thread, "a", text, "灯" * 2000)
        self.assertEqual(self.memory.get(self.thread, "a"), [
            dict(turn=1, user=text, assistant="灯" * 2000)])

    def test_least_recently_accessed_thread_is_evicted(self):
        for i in range(256):
            self.memory.put(("owner", str(i)), "a", "开灯", "好")
        self.assertTrue(self.memory.get(("owner", "0"), "a"))
        self.memory.put(self.thread, "a", "查灯", "亮")
        self.assertFalse(self.memory.get(("owner", "1"), "a"))
        self.assertTrue(self.memory.get(("owner", "0"), "a"))

    def test_concurrent_reads_never_split_pairs(self):
        def append(i):
            self.memory.put(self.thread, "a", f"问{i}", f"答{i}")
            for pair in self.memory.get(self.thread, "a"):
                self.assertEqual(pair["user"][1:], pair["assistant"][1:])

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(append, range(64)))
        self.assertEqual(len(self.memory.get(self.thread, "a")), 3)
