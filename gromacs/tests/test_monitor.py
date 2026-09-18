"""Run lock behaviour: a failed probe must not damage the holder's PID."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

from mdkit.exceptions import RunError
from mdkit.monitor import RunLock

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_HOLDER = """
import sys, time
sys.path.insert(0, %r)
from mdkit.monitor import RunLock
lock = RunLock(%r)
lock.acquire(timeout=0.0)
print("locked", flush=True)
time.sleep(30)
"""


class RunLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = self.tmp.name
        self.lock_path = os.path.join(self.run_dir, ".mdkit.lock")

    def test_failed_probe_keeps_holder_pid(self):
        """探测失败不得截断锁文件：ctl exec stop 靠它定位 mdrun。"""
        holder = subprocess.Popen(
            [sys.executable, "-c", _HOLDER % (_REPO, self.run_dir)],
            stdout=subprocess.PIPE,
        )
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), b"locked")
        self.assertTrue(open(self.lock_path).read().strip().isdigit())

        # 另一进程做一次失败的探测（watch/ctl 每次轮询都会这么做）
        probe = (
            "import sys\n"
            "sys.path.insert(0, %r)\n"
            "from mdkit.monitor import RunLock\n"
            "from mdkit.exceptions import RunError\n"
            "try:\n"
            "    RunLock(%r).acquire(timeout=0.0)\n"
            "except RunError:\n"
            "    print('blocked')\n" % (_REPO, self.run_dir)
        )
        out = subprocess.run(
            [sys.executable, "-c", probe], capture_output=True, text=True
        )
        self.assertEqual(out.stdout.strip(), "blocked")

        content = open(self.lock_path).read().strip()
        self.assertTrue(
            content.isdigit(),
            "探测后锁文件 PID 被清空: %r（ctl exec stop 将无法定位进程）" % content,
        )

    def test_failed_acquire_releases_handle(self):
        holder = RunLock(self.run_dir)
        holder.acquire(timeout=0.0)
        self.addCleanup(holder.release)
        contender = RunLock(self.run_dir)
        with self.assertRaises(RunError):
            contender.acquire(timeout=0.0)
        self.assertIsNone(contender._fh)

    def test_release_then_reacquire(self):
        lock = RunLock(self.run_dir)
        lock.acquire(timeout=0.0)
        self.assertTrue(open(self.lock_path).read().strip().isdigit())
        lock.release()
        again = RunLock(self.run_dir)
        again.acquire(timeout=0.0)
        self.addCleanup(again.release)
        self.assertEqual(open(self.lock_path).read().strip(), str(os.getpid()))


if __name__ == "__main__":
    unittest.main()
