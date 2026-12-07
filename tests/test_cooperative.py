import contextlib
import errno
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import agent_notify as notify

REAL_PUSH = notify.push


class CooperativeTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "state"),
        }))
        self.config = notify.config_path()
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({
            "pushover": {"token": "A" * 30, "user": "B" * 30, "label": None},
            "agents": {"codex": {"completion": False}, "claude": {"usage_limit": False}},
        }))
        self.config.chmod(0o600)
        notify.state_path().mkdir(parents=True)
        (notify.state_path() / "scheduler-installation.json").write_text(
            json.dumps({"config": str(self.config)}))
        self.push = stack.enter_context(patch.object(notify, "push"))
        self.active = stack.enter_context(patch.object(notify, "scheduler_active", return_value=True))

    def cli(self, *args, stdin=""):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["agent-notify", *args]), \
                patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            umask = os.umask(0o077)
            try:
                status = notify.main()
            finally:
                os.umask(umask)
        return status, stdout.getvalue().strip(), stderr.getvalue().strip()

    def test_send_stdin_repeated_without_automatic_state(self):
        self.active.return_value = False
        for _ in range(2):
            self.assertEqual(self.cli("send", "--title", "Title", stdin="one\ntwo\n")[0], 0)
        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(self.push.call_args.args[1:], ("[Requested] Title", "one\ntwo"))
        history = json.loads(self.cli("history")[1])
        self.assertEqual([row["status"] for row in history], ["accepted", "accepted"])
        self.assertNotEqual(history[0]["id"], history[1]["id"])
        self.assertFalse((notify.state_path() / "events.sqlite").exists())

    def test_rejection_network_and_invalid_config_exit_nonzero_without_secrets(self):
        for error, expected in (
            (HTTPError("https://example.invalid", 403, "A" * 30, None, None), "failed"),
            (notify.DeliveryRejected("A" * 30), "failed"),
            (URLError("B" * 30), "unknown"),
        ):
            self.push.side_effect = error
            status, _, output = self.cli("send", "--title", "test", "--message", "body")
            self.assertEqual(status, 1)
            self.assertNotIn("A" * 30, output)
            self.assertNotIn("B" * 30, output)
            self.assertEqual(json.loads(self.cli("history")[1])[0]["status"], expected)
        self.config.chmod(0o644)
        self.assertEqual(self.cli("send", "--title", "test", "--message", "body")[0], 1)

    def test_connection_denial_is_definite_but_post_write_error_is_unknown(self):
        self.push.side_effect = REAL_PUSH
        with patch("http.client.HTTPSConnection.connect",
                   side_effect=PermissionError(errno.EPERM, "private path")):
            status, _, output = self.cli("send", "--title", "test", "--message", "body")
        self.assertEqual(status, 1)
        self.assertIn("Request was not sent", output)
        self.assertIn("approval rule", output)
        self.assertNotIn("private path", output)
        self.assertEqual(json.loads(self.cli("history")[1])[0]["status"], "failed")
        with patch.object(notify.CooperativeConnection, "request",
                          side_effect=PermissionError(errno.EPERM, "after transmission")):
            status, _, output = self.cli("send", "--title", "test", "--message", "body")
        self.assertEqual(status, 1)
        self.assertIn("check connectivity and the device", output)
        self.assertNotIn("after transmission", output)
        self.assertEqual(json.loads(self.cli("history")[1])[0]["status"], "unknown")

    def test_lengths_and_empty_content(self):
        title = "π" * notify.TITLE_LIMIT
        self.assertEqual(self.cli("send", "--title", title, stdin="🟢" * 1024 + "\n")[0], 0)
        for args, body in ((("send", "--title", title + "a"), "hello"),
                           (("send", "--title", title), "A" * 1025),
                           (("send", "--title", title), ""),
                           (("send", "--title", title), "foo\0bar")):
            self.assertEqual(self.cli(*args, stdin=body)[0], 1)
        self.assertEqual(self.push.call_count, 1)

    def test_queue_history_cancellation_privacy_and_safety(self):
        content = "$(touch marker); echo `id`"
        status, job, _ = self.cli("schedule", "--in", "2m", "--title", content, stdin=content)
        self.assertEqual(status, 0)
        pending = json.loads(self.cli("scheduled")[1])
        self.assertEqual((pending[0]["id"], pending[0]["message"]), (job, content))
        db = notify.state_path() / "cooperative/jobs.sqlite"
        self.assertEqual(stat.S_IMODE(db.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(db.stat().st_mode), 0o600)
        self.assertEqual(self.cli("unschedule", job)[0], 0)
        self.assertEqual(self.cli("unschedule", job)[0], 1)
        self.assertEqual(json.loads(self.cli("scheduled")[1]), [])
        self.assertEqual(json.loads(self.cli("history")[1])[0]["status"], "cancelled")
        self.assertNotIn(content.encode(), db.read_bytes())
        self.assertEqual(self.cli("schedule", "--in", "2m;touch marker", "--title", "x",
                                  stdin=content)[0], 1)
        self.assertEqual(self.cli("schedule", "--in", "2m", "--title", "x", stdin="A" * 30)[0], 1)
        self.push.assert_not_called()

    def test_absolute_offset_and_scheduling_without_user_bus(self):
        from argparse import Namespace
        first = Namespace(at="2026-11-01T01:30-05:00", delay=None)
        second = Namespace(at="2026-11-01T01:30-06:00", delay=None)
        now = 1793000000
        self.assertEqual(notify.cooperative_due(second, now) - notify.cooperative_due(first, now), 3600)
        for stamp in ("2026-11-01T01:30", "2026-11-01T01:30Z; true"):
            with self.assertRaises(ValueError):
                notify.cooperative_due(Namespace(at=stamp, delay=None), now)
        self.active.return_value = False
        self.assertEqual(self.cli("schedule", "--in", "2m", "--title", "x", stdin="body")[0], 0)
        self.active.assert_not_called()
        (notify.state_path() / "scheduler-installation.json").unlink()
        self.assertEqual(self.cli("schedule", "--in", "2m", "--title", "x", stdin="body")[0], 1)

    def test_due_delivery_and_interrupted_claim(self):
        ids = [self.cli("schedule", "--in", "10m", "--title", "title", stdin="body")[1]
               for _ in range(3)]
        with notify.cooperative_db() as db, db:
            db.execute("UPDATE jobs SET due=0 WHERE id=?", (ids[0],))
            db.execute("UPDATE jobs SET status='sending' WHERE id=?", (ids[1],))
        self.assertEqual(self.cli("deliver-due")[0], 0)
        self.assertEqual(self.cli("deliver-due")[0], 0)
        self.push.assert_called_once()
        states = {row["id"]: row["status"] for row in json.loads(self.cli("history")[1])}
        self.assertEqual(states, {ids[0]: "accepted", ids[1]: "unknown"})
        self.assertEqual(json.loads(self.cli("scheduled")[1])[0]["id"], ids[2])

    def test_command_process_exit_status(self):
        command = [sys.executable, str(Path(notify.__file__)), "send", "--title", "bad"]
        process = subprocess.run(command, input="", capture_output=True, text=True, check=False)
        self.assertEqual(process.returncode, 1)
        self.assertIn("Message must contain", process.stderr)
