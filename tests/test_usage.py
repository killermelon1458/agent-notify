import concurrent.futures
import contextlib
import dataclasses
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import agent_notify as notify


NOW = 1796780000
META = {"source": "cli", "creator_account_id": "acct_fixture", "creator_user_id": "user_fixture"}


def observation(**changes):
    base = notify.UsageObservation("codex", "pool", "codex", "weekly", 10080,
                                   91.0, NOW + 200, NOW, "codex_rollout")
    return dataclasses.replace(base, **changes)


def rule(id="quota", **changes):
    return {"id": id, "remaining": [20, 10, 5], "actions": ["pushover"], **changes}


class UsageTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        self.temp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.temp / "state")}))
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        self.cfg = self.temp / "config.json"

    def set_config(self, usage):
        self.cfg.write_text(json.dumps({"usage": usage, "pushover": {"token": "A"*30, "user": "B"*30}}))
        self.cfg.chmod(0o600)

    def observe(self, *values, rules=None, now=NOW):
        with notify.usage_db() as db:
            return notify.record_usage(db, values, {"rules": rules or [rule()]}, self.cfg, now)

    def queued(self):
        with notify.usage_db() as db:
            return [(r["name"], json.loads(r["event"])) for r in
                    db.execute("SELECT name,event FROM actions ORDER BY id")]

    def test_recorded_shape_maps_duration_and_unknowns(self):
        record = {"type": "event_msg", "timestamp": "2026-12-08T12:34:56Z", "payload": {
            "type": "token_count", "info": {"total_token_usage": {"total_tokens": 9000}},
            "rate_limits": {"limit_id": "codex", "credits": {"balance": "private"},
                            "primary": {"window_minutes": 10080, "used_percent": 78.2, "resets_at": NOW+100},
                            "secondary": {"window_minutes": 300, "used_percent": False},
                            }}}
        week, short = notify.codex_usage(META, record)
        self.assertEqual((week.window, short.window), ("weekly", "five_hour"))
        self.assertEqual(week.metadata()["remaining_percent"], 21.8)
        self.assertIsNone(short.metadata()["remaining_percent"])
        self.assertIsNone(short.reset_at)
        self.assertNotIn("acct_fixture", str(week))
        self.assertNotIn("private", str(week))
        for source in ("exec", "vscode"):
            self.assertEqual(len(list(notify.codex_usage({**META, "source": source}, record))), 2)
        self.assertEqual(list(notify.codex_usage({**META, "source": {"subagent": "review"}}, record)), [])
        for invalid in (None, "missing", [], {}):
            self.assertEqual(list(notify.codex_usage(META, {
                **record, "payload": {"type": "token_count", "rate_limits": invalid}})), [])

    def test_claude_callback_and_malformed_values(self):
        payload = {"transcript_path": "/private", "rate_limits": {
            "five_hour": {"used_percentage": 99, "resets_at": NOW+80},
            "seven_day": {"used_percentage": float("nan"), "resets_at": "tomorrow"}}}
        first, second = notify.claude_usage(payload, "personal", NOW)
        self.assertEqual((first.agent, first.window, first.metadata()["remaining_percent"]),
                         ("claude", "five_hour", 1.0))
        self.assertIsNone(second.used_percent)
        self.assertIsNone(second.reset_at)
        self.assertNotIn("private", str(first))

    def test_initial_skip_any_window_and_bucket_rules(self):
        rules = [rule("all"), rule("weekly", window="weekly", bucket="codex", actions=["report"]),
                 rule("short", window="five_hour", remaining=[5])]
        short = observation(window="five_hour", duration_minutes=300, used_percent=98)
        other = observation(bucket="other")
        self.assertTrue(self.observe(observation(), short, other, rules=rules))
        jobs = self.queued()
        self.assertEqual([name for name, _ in jobs], ["pushover", "report", "pushover", "pushover"])
        self.assertEqual(jobs[0][1]["matches"], [{"rule": "all", "remaining": [20, 10]}])
        self.assertEqual(len(jobs[2][1]["matches"]), 2)
        self.assertEqual(jobs[3][1]["bucket"], "other")
        self.assertFalse(self.observe(observation(), rules=rules))

    def test_concurrent_sessions_restarts_stale_and_account_change(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda _: self.observe(observation()), range(12)))
        self.assertEqual(len(self.queued()), 1)
        self.assertFalse(self.observe(observation(observed_at=NOW-1, used_percent=99)))
        self.assertFalse(self.observe(observation(observed_at=NOW-700, pool="old")))
        self.assertFalse(self.observe(observation(reset_at=NOW-1, pool="expired")))
        self.assertTrue(self.observe(observation(observed_at=NOW+1, used_percent=98), now=NOW+1))
        self.assertEqual(self.queued()[1][1]["matches"][0]["remaining"], [5])
        self.assertTrue(self.observe(observation(pool="different")))

    def test_resets_missing_explicit_and_retired(self):
        self.assertTrue(self.observe(observation(reset_at=None)))
        self.assertFalse(self.observe(observation(reset_at=NOW+200, observed_at=NOW+1), now=NOW+1))
        # Changed reset time while the prior window is still active.
        self.assertFalse(self.observe(observation(reset_at=NOW+50, used_percent=10,
                                                  observed_at=NOW+2), now=NOW+2))
        self.assertTrue(self.observe(observation(reset_at=NOW+50, observed_at=NOW+3), now=NOW+3))
        self.assertFalse(self.observe(observation(reset_at=None, observed_at=NOW+3.5), now=NOW+3.5))
        self.assertFalse(self.observe(observation(reset_at=NOW+200, observed_at=NOW+4), now=NOW+4))
        self.assertTrue(self.observe(observation(reset_at=NOW+900, observed_at=NOW+51), now=NOW+51))
        self.assertEqual(len(self.queued()), 3)

    def test_unknown_and_unsupported_windows_never_trigger(self):
        self.assertFalse(self.observe(observation(used_percent=None),
                                      observation(window="minutes:15", duration_minutes=15)))
        self.assertEqual(self.queued(), [])

    def test_blocking_command_only_and_existing_dispatch(self):
        settings = {"blocking": [{"id": "blocked", "actions": ["report"]}],
                    "commands": {"report": {"argv": ["/usr/bin/true"]}}}
        event = notify.Event("claude", "usage_limit", "session-fixture", "/private")
        with notify.usage_db() as db:
            self.assertTrue(notify.record_blocking(db, event, settings, self.cfg, NOW))
            self.assertFalse(notify.record_blocking(db, event, settings, self.cfg, NOW+10))
        name, event_json = self.queued()[0]
        self.assertEqual((name, event_json["type"]), ("report", "usage_limit"))
        self.assertNotIn("/private", str(event_json))
        with patch.object(notify, "collect_usage", side_effect=None) as collect, \
                patch.object(notify, "dispatch") as existing:
            notify.guarded_dispatch(event, self.cfg)
        collect.assert_called_once_with(self.cfg, event=event)
        existing.assert_called_once_with(event, self.cfg)

    def test_command_safety_exit_status_and_timeout(self):
        script = self.temp / "record.py"
        output = self.temp / "out"
        script.write_text("import json, os, sys\n"
                          "with open(sys.argv[1], 'w') as f:\n"
                          "    json.dump([sys.argv[2], os.getenv('SECRET_TEST'), os.getcwd(), "
                          "json.load(sys.stdin)], f)\n")
        arg = "$(touch should-not-exist); ||"
        command = {"argv": ["/usr/bin/python3", str(script), str(output), arg], "timeout_seconds": 1}
        with patch.dict(os.environ, {"SECRET_TEST": "confidential"}):
            result = notify.execute_usage_command(command, {"remaining_percent": 2})
            self.assertEqual((result.status, result.exit_code), ("completed", 0))
        self.assertEqual(json.loads(output.read_text()), [arg, None, "/", {"remaining_percent": 2}])
        for command, expected in (
            ({"argv": ["/missing"]}, ("launch_failed", None)),
            ({"argv": ["/usr/bin/false"]}, ("failed", 1)),
            ({"argv": ["/usr/bin/sleep", "30"], "timeout_seconds": 1}, ("timeout", None)),
        ):
            result = notify.execute_usage_command(command, {})
            self.assertEqual((result.status, result.exit_code), expected)

    def test_detached_worker_and_read_only_diagnostics(self):
        out = self.temp / "worker-output"
        script = self.temp / "worker.py"
        script.write_text(f"import pathlib, sys, time\ntime.sleep(1)\n"
                          f"pathlib.Path({str(out)!r}).write_text(sys.stdin.read())\n")
        settings = {"rules": [rule(actions=["one", "pushover"])],
                    "commands": {"one": {"argv": ["/usr/bin/python3", str(script)]}}}
        # No Pushover credentials in this fixture. Its lane records a failure
        # without opening a socket, independently of the sleeping command.
        self.set_config(settings)
        self.cfg.write_text(json.dumps({"usage": settings}))
        with notify.usage_db() as db:
            notify.record_usage(db, [observation()], settings, self.cfg, NOW)
            started = time.monotonic()
            notify.kick_usage_workers(db, self.cfg)
            self.assertLess(time.monotonic() - started, 0.8)
            self.assertFalse(out.exists())
        for worker in notify.USAGE_WORKERS:
            worker.wait(timeout=5)
        notify.USAGE_WORKERS.clear()
        self.assertEqual(json.loads(out.read_text())["type"], "usage_threshold")
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertEqual(notify.usage_report(self.cfg), 0)
        outcomes = {row["lane"]: row["status"] for row in json.loads(report.getvalue())["action_outcomes"]}
        self.assertEqual(outcomes, {"command": "completed", "pushover": "delivery_unconfirmed"})
        path = notify.usage_db_path()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_pushover_worker_and_inert_config(self):
        settings = {"rules": [rule()]}
        self.set_config(settings)
        self.observe(observation())
        with notify.usage_db() as db:
            row = db.execute("SELECT * FROM actions").fetchone()
        with patch.object(notify, "push") as push:
            self.assertEqual(notify.run_usage_action(self.cfg, row), ("accepted", None, None))
            self.assertIn("9% remaining", push.call_args.args[2])
            self.set_config({})
            self.assertEqual(notify.run_usage_action(self.cfg, row), ("config_changed", None, None))
            push.assert_called_once()

    def test_configuration_validation(self):
        self.assertEqual(notify.usage_settings({}), {})
        for config in ({"commands": {"one": {"argv": ["relative"]}}},
                       {"rules": [rule(actions=["not-defined"])]},
                       {"rules": [rule(remaining=[False])]},
                       {"blocking": [{"id": "b", "actions": ["pushover"]}]},
                       {"rules": [rule(window="primary")]}):
            with self.assertRaises(ValueError):
                notify.usage_settings({"usage": config})
