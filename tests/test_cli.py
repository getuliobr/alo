import os
import tempfile
import unittest
from unittest import mock

from callme import __main__ as cli
from callme import client


class FilePathsTest(unittest.TestCase):
    """The daemon runs in another working directory, so --file paths must reach it absolute."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, old)
        self.cwd = os.getcwd()  # resolved, e.g. /private/var/... on macOS
        patcher = mock.patch.object(client, "request", return_value=0)  # never reach the real daemon
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def sent(self, argv):
        self.assertEqual(cli.main(argv), 0)
        return self.request.call_args[0][0]

    def test_send(self):
        req = self.sent(["send", "hi", "--file", "a.txt", "--file", "/abs/b.png"])
        self.assertEqual(req["files"], [os.path.join(self.cwd, "a.txt"), "/abs/b.png"])

    def test_ask(self):
        req = self.sent(["ask", "hi?", "--file", "sub/c.pdf", "--timeout", "5"])
        self.assertEqual(req["files"], [os.path.join(self.cwd, "sub", "c.pdf")])

    def test_no_files(self):
        self.assertEqual(self.sent(["send", "hi"])["files"], [])


if __name__ == "__main__":
    unittest.main()
