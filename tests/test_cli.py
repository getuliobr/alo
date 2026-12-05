import os
import tempfile
import unittest
from unittest import mock

from alo import __main__ as cli
from alo import client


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


class SendVoiceFlagTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(client, "request", return_value=0)  # never reach the real daemon
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def test_voice_flag_reaches_the_daemon_with_a_longer_timeout(self):
        self.assertEqual(cli.main(["send", "oi", "--voice", "--to", "friend", "--reply", "last"]), 0)
        req, timeout = self.request.call_args[0]
        self.assertEqual(req, {"cmd": "send", "text": "oi", "files": [], "to": "friend", "reply": "last", "voice": True})
        self.assertGreater(timeout, 60)

    def test_plain_send_has_no_voice_key(self):
        # A daemon still running older code must keep taking plain sends.
        cli.main(["send", "oi"])
        req, timeout = self.request.call_args[0]
        self.assertEqual(req, {"cmd": "send", "text": "oi", "files": []})
        self.assertEqual(timeout, 60)


class ReactTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(client, "request", return_value=0)  # never reach the real daemon
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def test_react(self):
        cli.main(["react", "4821", "👍"])
        self.assertEqual(self.request.call_args[0][0], {"cmd": "react", "message": "4821", "emoji": "👍"})

    def test_react_to_friend_and_remove(self):
        cli.main(["react", "last", "👍", "--to", "friend", "--remove"])
        self.assertEqual(
            self.request.call_args[0][0],
            {"cmd": "react", "message": "last", "emoji": "👍", "to": "friend", "remove": True},
        )


class AskConfirmTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(client, "request", return_value=0)  # never reach the real daemon
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def test_confirm_flag(self):
        cli.main(["ask", "Posso?", "--confirm", "--timeout", "30"])
        self.assertEqual(
            self.request.call_args[0][0], {"cmd": "ask", "text": "Posso?", "timeout": 30, "files": [], "confirm": True}
        )

    def test_choices(self):
        cli.main(["ask", "Qual?", "--choices", "Um", "Dois", "Três", "--timeout", "30"])
        req = self.request.call_args[0][0]
        self.assertEqual(req["choices"], ["Um", "Dois", "Três"])
        self.assertEqual((req["text"], req["timeout"]), ("Qual?", 30))

    def test_plain_ask_has_no_confirm_key(self):
        # A daemon still running older code must keep taking plain asks.
        cli.main(["ask", "Posso?"])
        self.assertNotIn("confirm", self.request.call_args[0][0])
        self.assertNotIn("choices", self.request.call_args[0][0])


class HistoryCliTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(client, "request", return_value=0)  # never reach the real daemon
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_and_n(self):
        cli.main(["history"])
        self.assertEqual(self.request.call_args[0], ({"cmd": "history", "limit": 20}, 60))
        cli.main(["history", "-n", "50"])
        self.assertEqual(self.request.call_args[0][0], {"cmd": "history", "limit": 50})

    def test_no_to(self):
        # The user's DM only: a friend's older history stays unread.
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            cli.main(["history", "--to", "friend"])
        self.request.assert_not_called()


class MuteCliTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(client, "request", return_value=0)  # never reach the real daemon
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def test_mute_and_unmute(self):
        for cmd in ("mute", "unmute"):
            cli.main([cmd, "somefriend"])
            self.assertEqual(self.request.call_args[0][0], {"cmd": cmd, "name": "somefriend"})


class PlayCliTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(client, "request", return_value=0)  # never reach the real daemon
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def test_file_path_goes_absolute(self):
        cli.main(["play", "music/song.mp3", "--volume", "0.3"])
        req = self.request.call_args[0][0]
        self.assertEqual(req, {"cmd": "play", "source": os.path.abspath("music/song.mp3"), "volume": 0.3})

    def test_url_is_kept_and_default_volume(self):
        cli.main(["play", "https://video.example.com/watch?v=abc"])
        self.assertEqual(
            self.request.call_args[0][0], {"cmd": "play", "source": "https://video.example.com/watch?v=abc", "volume": 0.5}
        )

    def test_stop(self):
        cli.main(["play", "--stop"])
        self.assertEqual(self.request.call_args[0][0], {"cmd": "play", "stop": True})

    def test_needs_a_source(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            cli.main(["play"])
        self.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
