"""命令行冒烟测试：确认隔离模式（python -I）下各子命令可用。"""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ConsoleSmokeTest(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-I", "release_console.py", *args],
            cwd=ROOT, check=True, capture_output=True, text=True,
            encoding="utf-8",
        )

    def test_all_subcommands_exit_zero(self):
        for command in ("parcels", "timeline", "labels", "pulls", "lots"):
            with self.subTest(command=command):
                run = self._run(command)
                self.assertTrue(run.stdout.strip())

    def test_explain_locates_counter_and_handoff(self):
        run = self._run("explain", "parcel-c")
        self.assertIn("case-B", run.stdout)
        self.assertIn("撤销", run.stdout)
        self.assertIn("wash-14", run.stdout)

    def test_unknown_parcel_exits_nonzero(self):
        run = subprocess.run(
            [sys.executable, "-I", "release_console.py", "explain", "nope"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertNotEqual(run.returncode, 0)


if __name__ == "__main__":
    unittest.main()
