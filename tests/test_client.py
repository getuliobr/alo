"""The CLI starts the daemon detached, so killing the CLI's process tree leaves the daemon running."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from alo import client


def ppid(pid: int) -> int:
    return int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout.strip())


class SpawnTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(client, "LOG", Path(tmp.name) / "daemon.log")
        p.start()
        self.addCleanup(p.stop)

    def test_daemon_is_not_a_descendant_of_the_cli(self):
        pid, code = client._spawn_daemon([sys.executable, "-c", "import time; time.sleep(20)"])
        self.addCleanup(lambda: client._alive(pid) and os.kill(pid, 9))
        self.assertIsNone(code)
        self.assertTrue(client._alive(pid))
        # Reparented to launchd/init, not left under this process.
        self.assertNotEqual(ppid(pid), os.getpid())
        self.assertEqual(ppid(pid), 1)
        self.assertEqual(os.getsid(pid), pid)  # its own session

    def test_an_early_exit_code_is_reported(self):
        _, code = client._spawn_daemon([sys.executable, "-c", "raise SystemExit(3)"])
        self.assertEqual(code, 3)

    def test_ensure_daemon_fails_fast_when_the_daemon_dies(self):
        with mock.patch.object(client, "daemon_running", return_value=False), \
             mock.patch.object(client, "_spawn_daemon", return_value=(999999, 1)), \
             mock.patch.object(client, "STATE_DIR", client.LOG.parent):
            start = time.monotonic()
            with self.assertRaises(SystemExit):
                client.ensure_daemon()
            self.assertLess(time.monotonic() - start, 5)
