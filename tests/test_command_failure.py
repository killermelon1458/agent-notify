import contextlib
import io
import json
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

import agent_notify as notify


EVENT = {
    "schema": 1, "type": "usage_threshold", "agent": "codex", "window": "weekly",
    "remaining_percent": 2, "matches": [{"rule": "quota", "remaining": [5]}],
}
CONFIG = {"pushover": {"token": "A" * 30, "user": "B" * 30}}


def command(source, **options):
    return {"argv": ["/usr/bin/python3", "-c", source], "notify_on_failure": True, **options}


class CommandFailureTests(unittest.TestCase):
    def execute(self, cmd, event=EVENT):
        result = notify.execute_usage_command(cmd, event)
        return result, notify.failure_alert_message("probe-command", event, result, cmd, CONFIG)

    def test_success_and_disabled_notifications(self):
        for cmd, status in (
            (command("print('success')", failure_output="both"), "completed"),
            ({"argv": ["/usr/bin/false"], "failure_output": "both"}, "failed"),
            (command("raise SystemExit(2)", notify_on_failure=False,
                     failure_output="both"), "failed"),
        ):
            with self.subTest(cmd=cmd):
                result, message = self.execute(cmd)
                self.assertEqual(result.status, status)
                self.assertIsNone(message)
        result, _ = self.execute(command("raise SystemExit(3)", notify_on_failure=False,
                                        failure_output="both"))
        self.assertFalse(result.output)

    def test_nonzero_metadata_and_exact_stream_selection(self):
        program = "import sys; print('STDOUT_ONLY'); print('STDERR_ONLY', file=sys.stderr); sys.exit(7)"
        for selection in ("none", "stdout", "stderr", "both"):
            with self.subTest(selection=selection):
                result, message = self.execute(command(program, failure_output=selection))
                self.assertEqual((result.status, result.exit_code), ("failed", 7))
                for field in ("probe-command", "Usage threshold reached (Codex)",
                              "weekly", "2% remaining", "Exit status 7", "Duration: "):
                    self.assertIn(field, message)
                self.assertEqual("STDOUT_ONLY" in message, selection in ("stdout", "both"))
                self.assertEqual("STDERR_ONLY" in message, selection in ("stderr", "both"))
        _, message = self.execute(command(program, failure_output="both", failure_output_limit=0))
        self.assertNotIn("STD", message)

    def test_launch_error_and_unexpected_signal(self):
        result, message = self.execute(
            {"argv": ["/missing/private/script"], "notify_on_failure": True},
            {"type": "usage_limit", "agent": "claude"},
        )
        self.assertEqual(result.status, "launch_failed")
        self.assertIn("Blocking usage limit (Claude Code)", message)
        self.assertIn("Could not launch", message)
        self.assertNotIn("/missing", message)
        result, message = self.execute(command("import os, signal; os.kill(os.getpid(), signal.SIGTERM)"))
        self.assertEqual((result.status, result.exit_code), ("terminated", -signal.SIGTERM))
        self.assertIn("SIGTERM", message)

    def test_timeout_can_report_partial_output(self):
        result, message = self.execute(command(
            "import time; print('started', flush=True); time.sleep(30)",
            timeout_seconds=1, failure_output="stdout",
        ))
        self.assertEqual(result.status, "timeout")
        self.assertIn("Execution timed out", message)
        self.assertIn("started", message)
        self.assertLess(result.duration, 4)

    def test_configured_and_provider_output_limits(self):
        program = """import sys
print('A' * 30, 'x' * 5000)
print('B' * 30, 'y' * 5000, file=sys.stderr)
sys.exit(1)
"""
        for limit in (36, notify.MESSAGE_LIMIT):
            with self.subTest(limit=limit):
                result, message = self.execute(command(program, failure_output="both",
                                                       failure_output_limit=limit))
                self.assertEqual(result.status, "failed")
                self.assertLessEqual(len(message), notify.MESSAGE_LIMIT)
                stdout = message.split("\nstdout:\n", 1)[1].split("\nstderr:\n", 1)[0]
                stderr = message.split("\nstderr:\n", 1)[1].split("\n[Command output truncated]", 1)[0]
                self.assertLessEqual(len(stdout) + len(stderr), limit)
                self.assertIn("Exit status 1", message)
                self.assertIn("Duration: ", message)
                self.assertIn("[Command output truncated]", message)
                self.assertIn("[redacted]", message)
                self.assertNotIn("A" * 30, message)
                self.assertNotIn("B" * 30, message)
                self.assertIn("stdout:", message)
                self.assertIn("stderr:", message)

    def test_excessive_output_is_drained_even_while_stdin_is_unread(self):
        program = """import os
for _ in range(256):
    os.write(1, b'x' * 16384)
    os.write(2, b'y' * 16384)
raise SystemExit(12)
"""
        result, message = self.execute(command(program, failure_output="both",
                                               failure_output_limit=40, timeout_seconds=5),
                                       {**EVENT, "fixture": "z" * 100000})
        self.assertEqual((result.status, result.exit_code), ("failed", 12))
        self.assertEqual(set(result.output), {"stdout", "stderr"})
        for stream in result.output.values():
            self.assertLessEqual(len(stream.data), 4 * 40 + 128)
            self.assertTrue(stream.truncated)
        self.assertIn("[Command output truncated]", message)

    def test_failure_job_is_independent_persistent_once_and_cannot_recurse(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"XDG_STATE_HOME": temp}):
            old_umask = os.umask(0o077)
            self.addCleanup(os.umask, old_umask)
            path = Path(temp) / "config.json"
            settings = {"commands": {"one": command("raise SystemExit(4)")}}
            path.write_text(json.dumps({**CONFIG, "usage": settings}))
            with notify.usage_db() as db:
                with db:
                    notify.queue_usage_actions(db, path, settings, EVENT,
                                               {"one": EVENT["matches"]}, 1)
                    db.execute("UPDATE actions SET status='running'")
                row = db.execute("SELECT * FROM actions").fetchone()
                result = notify.run_usage_action(path, row)
                self.assertTrue(notify.finish_usage_action(db, row, *result))
                self.assertFalse(notify.finish_usage_action(db, row, *result))
            with notify.usage_db() as db, patch.object(notify, "push", side_effect=OSError) as push:
                with db:
                    db.execute("UPDATE actions SET status='running' WHERE lane='pushover'")
                queued = db.execute("SELECT * FROM actions WHERE lane='pushover'").fetchone()
                self.assertEqual(json.loads(queued["event"])["execution_id"], row["id"])
                result = notify.run_usage_action(path, queued)
                self.assertEqual(result, ("delivery_unconfirmed", None, None))
                self.assertFalse(notify.finish_usage_action(db, queued, *result))
                push.assert_called_once()
                self.assertEqual(db.execute("SELECT COUNT(*) FROM actions").fetchone()[0], 2)
                alert = db.execute("SELECT event FROM actions WHERE lane='pushover'").fetchone()
                self.assertNotIn("message", json.loads(alert["event"]))
            with contextlib.redirect_stdout(io.StringIO()) as report:
                notify.usage_report(path)
            self.assertNotIn("Exit status 4", report.getvalue())

    def test_failure_config_validation(self):
        for opts in ({"notify_on_failure": 1}, {"failure_output": "all"},
                     {"failure_output_limit": -1}, {"failure_output_limit": True},
                     {"failure_output_limit": notify.MESSAGE_LIMIT + 1}):
            with self.assertRaisesRegex(ValueError, "failure notification options"):
                notify.usage_settings({"usage": {"commands": {"one": command("pass", **opts)}}})
