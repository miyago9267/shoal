"""tools/run_tests.py 的失敗摘要：失敗 id、完整輸出暫存檔與重跑指令。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[1] / "tools" / "run_tests.py"
RERUN = "python3 tools/run_tests.py "


class FailureReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("tools", "tests", "tmp"):
            (self.root / name).mkdir()
        shutil.copyfile(RUNNER, self.root / "tools" / "run_tests.py")

    def run_suite(self, body, *args):
        (self.root / "tests" / "test_x.py").write_text(body, encoding="utf-8")
        tmp = str(self.root / "tmp")
        proc = subprocess.run(
            [sys.executable, str(self.root / "tools" / "run_tests.py"), "-j", "2", *args],
            env=dict(os.environ, TMPDIR=tmp, TMP=tmp, TEMP=tmp),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return proc.returncode, proc.stdout.splitlines()

    def log_text(self, lines):
        path = next(l for l in lines if l.startswith("完整失敗輸出：")).split("：", 1)[1]
        return Path(path).read_text(encoding="utf-8")

    def test_many_failures_are_capped_and_rerun_covers_all(self):
        code, lines = self.run_suite(
            "import unittest\nclass A(unittest.TestCase):\n    def test_ok(self): pass\n"
            + "".join(f"    def test_f{i:02}(self): self.fail('boom{i:02}')\n" for i in range(22))
        )
        self.assertEqual(code, 1)
        summary = next(i for i, l in enumerate(lines) if l.startswith("FAILED (failures=22"))
        tail = lines[summary:]
        self.assertEqual(sum(l.startswith("  test_x.A.test_f") for l in tail), 20)
        self.assertIn("  ……另有 2 個", tail)
        ids = [f"test_x.A.test_f{i:02}" for i in range(22)]
        self.assertTrue(lines[-1].startswith(RERUN))
        self.assertEqual(sorted(lines[-1][len(RERUN):].split()), ids)
        log = self.log_text(lines)
        self.assertIn("Traceback", log)
        self.assertTrue(all(f"boom{i:02}" in log for i in range(22)))

    def test_special_ids_become_rerunnable_selectors(self):
        code, lines = self.run_suite(
            "import unittest\n"
            "class A(unittest.TestCase):\n"
            "    def test_sub(self):\n"
            "        for i in range(2):\n"
            "            with self.subTest(i=i): self.fail('x')\n"
            "    @unittest.expectedFailure\n"
            "    def test_unexpected(self): pass\n"
            "class B(unittest.TestCase):\n"
            "    @classmethod\n"
            "    def setUpClass(cls): raise RuntimeError('x')\n"
            "    def test_b(self): pass\n"
        )
        self.assertEqual(code, 1)
        selectors = lines[-1][len(RERUN):].split()
        self.assertEqual(sorted(selectors), ["test_x.A.test_sub", "test_x.A.test_unexpected", "test_x.B"])

    def test_import_error_lists_the_module(self):
        code, lines = self.run_suite("raise ImportError('broken')\n")
        self.assertEqual((code, lines[-1]), (1, RERUN + "test_x"))
        self.assertIn("broken", self.log_text(lines))

    def test_passing_run_prints_no_report(self):
        code, lines = self.run_suite(
            "import unittest\nclass A(unittest.TestCase):\n    def test_ok(self): pass\n"
        )
        self.assertEqual((code, lines[-1]), (0, "OK"))
        self.assertEqual(list((self.root / "tmp").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
