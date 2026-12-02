"""Unit tests for LiveRepoMCP Truncator (TASK-04)."""

import unittest

from live_repo_mcp.core.truncator import (
    truncate_items_by_bytes,
    truncate_list,
    truncate_snippet,
    truncate_text_lines,
)


class TestTruncator(unittest.TestCase):
    def test_truncate_text_lines_no_truncation(self):
        text = "Line 1\nLine 2\nLine 3"
        res, is_tr = truncate_text_lines(text, max_lines=10, max_bytes=1000)
        self.assertFalse(is_tr)
        self.assertEqual(res, text)

    def test_truncate_text_lines_empty_string(self):
        res, is_tr = truncate_text_lines("", max_lines=10, max_bytes=1000)
        self.assertFalse(is_tr)
        self.assertEqual(res, "")

    def test_truncate_text_lines_by_max_lines(self):
        lines = [f"Line {i}" for i in range(250)]
        text = "\n".join(lines)
        res, is_tr = truncate_text_lines(text, max_lines=200, max_bytes=100000)
        self.assertTrue(is_tr)
        res_lines = res.splitlines()
        self.assertLessEqual(len(res_lines), 202)
        self.assertIn("Line 0", res)
        self.assertIn("Line 199", res)
        self.assertNotIn("Line 200", res)
        self.assertIn("Truncated", res)
        self.assertIn("200 of 250 lines", res)

    def test_truncate_text_lines_by_max_bytes(self):
        # 10 lines, each 50 chars => ~500 bytes. max_bytes=150
        lines = [f"Line {i:02d}: " + ("x" * 40) for i in range(10)]
        text = "\n".join(lines)
        res, is_tr = truncate_text_lines(text, max_lines=50, max_bytes=150)
        self.assertTrue(is_tr)
        self.assertIn("Truncated", res)
        self.assertIn("bytes", res)

    def test_truncate_text_lines_multibyte_safe(self):
        # Multi-byte UTF-8 characters (Vietnamese accents)
        vietnamese_text = "Tiếng Việt kiểm thử đa byte an toàn và bảo mật cao"
        res, is_tr = truncate_text_lines(vietnamese_text, max_lines=5, max_bytes=20)
        self.assertTrue(is_tr)
        self.assertIn("Truncated", res)
        # Verify decoding did not corrupt into invalid characters
        self.assertIsInstance(res, str)

    def test_truncate_list_no_truncation(self):
        items = list(range(30))
        res, is_tr = truncate_list(items, max_count=50)
        self.assertFalse(is_tr)
        self.assertEqual(len(res), 30)
        self.assertEqual(res, items)

    def test_truncate_list_with_truncation(self):
        items = list(range(100))
        res, is_tr = truncate_list(items, max_count=50)
        self.assertTrue(is_tr)
        self.assertEqual(len(res), 50)
        self.assertEqual(res, list(range(50)))

    def test_truncate_list_non_list_iterable(self):
        items_gen = range(60)
        res, is_tr = truncate_list(items_gen, max_count=50)  # type: ignore
        self.assertTrue(is_tr)
        self.assertEqual(len(res), 50)

    def test_truncate_snippet_bounds_lines_and_chars(self):
        self.assertEqual(truncate_snippet("   hello world  \n"), "hello world")
        long_line = "x" * 300
        clipped = truncate_snippet(long_line, max_chars=50)
        self.assertEqual(len(clipped), 50)
        self.assertTrue(clipped.endswith("..."))

        multi = "line1\nline2\nline3\nline4"
        clipped_multi = truncate_snippet(multi, max_chars=200, max_lines=2)
        self.assertEqual(clipped_multi, "line1\nline2...")

    def test_truncate_items_by_bytes(self):
        items = [{"file": f"f{i}.py", "line": i, "snippet": "a" * 80} for i in range(10)]
        kept, is_tr = truncate_items_by_bytes(items, max_bytes=300)
        self.assertTrue(is_tr)
        self.assertGreaterEqual(len(kept), 1)
        self.assertLess(len(kept), len(items))

        # Always preserves at least 1 item even when a single item exceeds max_bytes
        kept_one, is_tr_one = truncate_items_by_bytes(items[:1], max_bytes=10)
        self.assertFalse(is_tr_one)
        self.assertEqual(len(kept_one), 1)


if __name__ == "__main__":
    unittest.main()
