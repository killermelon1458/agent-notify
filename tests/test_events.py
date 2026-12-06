import collections
import concurrent.futures
import dataclasses
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import agent_notify as notify

CODEX = {"source": "cli", "id": "session-one", "cwd": "/work/project"}
CLAUDE = {"session_id": "session-one", "cwd": "/work/project"}
STAMP = "2026-01-15T08:00:00Z"
CLAUDE_QUOTA = "You've hit your 5-hour limit · resets 11:40am (America/Chicago)"
CODEX_QUOTA = (
    "You’ve hit your usage limit. Upgrade to Pro, visit https://example.invalid to "
    "purchase more credits or try again at Jan 15th, 2026 11:40 AM."
)


def codex(kind="task_complete", **fields):
    return {"type": "event_msg", "timestamp": STAMP, "payload": {
        "type": kind, "turn_id": "turn-one", "root_turn_id": "turn-one", **fields,
    }}


def claude(kind="Stop", **fields):
    return {**CLAUDE, "hook_event_name": kind, **fields}


def bytes_record(record):
    return json.dumps(record).encode() + b"\n"


class EventTests(unittest.TestCase):
    def test_unmarked_native_codex_stop_dispatches_once(self):
        payload = {
            "session_id": "native-session",
            "turn_id": "native-turn",
            "cwd": "/work/native-project",
            "last_assistant_message": "The requested work is blocked pending your decision.",
        }
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ), patch.object(notify, "load_config", return_value={
            "pushover": {"token": "A" * 30, "user": "B" * 30}
        }), patch.object(notify, "push") as push:
            with patch.object(notify, "notification", return_value=("title", "message")):
                event = notify.codex_stop_event(payload)
                self.assertEqual(event.summary, payload["last_assistant_message"])
                notify.dispatch(event, Path(temp) / "unused.json")
                notify.dispatch(notify.codex_stop_event(payload), Path(temp) / "unused.json")
            push.assert_called_once_with(
                {"pushover": {"token": "A" * 30, "user": "B" * 30}},
                "title", "message",
            )

    def test_codex_completion_only_on_final_marker_and_terminal_record(self):
        message = "Changed the tests.\n" + notify.MARKER
        result = notify.codex_event(CODEX, codex(last_agent_message=message))
        self.assertEqual((result.category, result.identity, result.summary),
                         ("completion", "turn-one", "Changed the tests."))
        for item in (
            codex("task_started", last_agent_message=message),
            codex("agent_message", last_agent_message=message),
            codex("turn_aborted", last_agent_message=message),
            codex(last_agent_message="I finished the first task."),
            codex(last_agent_message=message + "\nPlease choose an option"),
            codex(last_agent_message=message, error={"codex_error_info": "other"}),
            codex(last_agent_message=message, root_turn_id="parent"),
        ):
            with self.subTest(item=item):
                self.assertIsNone(notify.codex_event(CODEX, item))

    def test_codex_terminal_quota_and_reset(self):
        error = {"code": 429, "message": CODEX_QUOTA,
                 "codex_error_info": "usage_limit_exceeded"}
        result = notify.codex_event(CODEX, codex(error=error))
        self.assertEqual(result.reset, "Jan 15th, 2026 11:40 AM")
        self.assertEqual(result.intervention, "Credits can restore access sooner.")
        self.assertEqual(result.category, "usage_limit")
        for key in ("context_window_exceeded", "server_overloaded", "rate_limit_exceeded", "other"):
            self.assertIsNone(notify.codex_event(
                CODEX, codex(error={**error, "codex_error_info": key})))
        self.assertIsNone(notify.codex_event(CODEX, codex("error", error=error)))
        self.assertIsNone(notify.codex_event(CODEX, codex("context_compacted", error=error)))

    def test_source_filters_nested_workers_and_exec(self):
        record = codex(last_agent_message=notify.MARKER)
        for source in ("exec", "vscode", "unknown", {"subagent": "review"}):
            self.assertIsNone(notify.codex_event({**CODEX, "source": source}, record))
        self.assertIsNone(notify.codex_event({**CODEX, "parent_thread_id": "root"}, record))
        for key in ("agent_id", "teammate_name", "parent_session_id", "is_subprocess"):
            self.assertIsNone(notify.claude_event(claude(last_assistant_message=notify.MARKER,
                                                         **{key: "child"})))
        self.assertIsNone(notify.claude_event(claude(
            last_assistant_message=notify.MARKER,
            transcript_path="/projects/a/subagents/agent-a.jsonl",
        )))

    def test_claude_completion_and_intermediate_events(self):
        marked = "The assignment is finished.\n" + notify.MARKER
        result = notify.claude_event(claude(last_assistant_message=marked, turn_id="t"))
        self.assertEqual((result.summary, result.identity, result.category),
                         ("The assignment is finished.", "t", "completion"))
        self.assertIsNone(notify.claude_event(claude(last_assistant_message="First step done")))
        for event in ("PreToolUse", "Notification", "SubagentStop", "PostCompact",
                      "TaskCompleted", "TeammateIdle", "UserPromptSubmit"):
            self.assertIsNone(notify.claude_event(claude(event, last_assistant_message=marked)))
        for pending in ("background_tasks", "session_crons"):
            self.assertIsNone(notify.claude_event(claude(last_assistant_message=marked,
                                                         **{pending: [{"id": "waiting"}]})))

    def test_claude_quota_vs_transient_failure(self):
        result = notify.claude_event(claude("StopFailure", error="rate_limit",
                                           last_assistant_message=CLAUDE_QUOTA))
        self.assertEqual((result.category, result.reset, result.intervention),
                         ("usage_limit", "11:40am (America/Chicago)", "Wait for the reset."))
        for failure in (
            {"error": "rate_limit", "error_details": "429 Too Many Requests"},
            {"error": "server_error", "error_details": "529 overloaded"},
            {"error": "max_output_tokens", "last_assistant_message": CLAUDE_QUOTA},
            {"error": "billing_error", "last_assistant_message": "Payment instrument invalid"},
            {"error": "invalid_request", "last_assistant_message": "Context window exhausted"},
        ):
            self.assertIsNone(notify.claude_event(claude("StopFailure", **failure)))
        result = notify.claude_event(claude("StopFailure", error="billing_error",
                                          error_details={"code": "insufficient_credits"}))
        self.assertIn("Add credits", result.intervention)

    def test_structured_resets_and_equivalent_display_formats(self):
        details = {"resets_at": 1768477200}
        self.assertEqual(notify.reset_time(details, "", "codex"),
                         "2026-01-15T11:40:00+00:00")
        self.assertEqual(notify.reset_time({"reset_at": "2026-06-01T08:00:00Z"}, "", "claude"),
                         "2026-06-01T08:00:00+00:00")
        now = dt.datetime(2026, 1, 15, 8, tzinfo=dt.timezone.utc).timestamp()
        self.assertEqual(notify.quota_window("Jan 15th, 2026 11:40 AM (UTC)", now),
                         notify.quota_window("11:40am (UTC)", now))
        self.assertEqual(notify.reset_time({}, "retry after 30 seconds", "claude"), "")

    def test_claude_real_user_identity_ignores_hook_and_tool_output(self):
        with tempfile.TemporaryDirectory() as temp:
            f = Path(temp) / "session.jsonl"
            f.write_bytes(b"".join(map(bytes_record, (
                {"type": "user", "uuid": "prompt", "message": {"content": "Build it"}},
                {"type": "user", "uuid": "hook", "isMeta": True,
                 "message": {"content": "Hook instruction"}},
                {"type": "user", "uuid": "tool",
                 "message": {"content": [{"type": "tool_result", "content": "Done"}]}},
            ))))
            payload = claude(last_assistant_message=notify.MARKER, transcript_path=str(f))
            self.assertEqual(notify.claude_event(payload).identity, "prompt")
            with f.open("ab") as stream:
                stream.write(bytes_record({"type": "user", "uuid": "followup",
                                           "message": {"content": "Do it again"}}))
            self.assertEqual(notify.claude_event(payload).identity, "followup")

    def test_subprocess_entrypoint(self):
        with patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-ts"}):
            self.assertFalse(notify.claude_cli_process())


class RolloutTests(unittest.TestCase):
    def test_multiple_sessions_partial_writes_historical_events_and_resume(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            day = root / "2026/01/01"
            day.mkdir(parents=True)
            delivered = []
            since = dt.datetime.fromisoformat(STAMP).timestamp()
            watcher = notify.Rollouts(root, since, lambda event: delivered.append(event) if event else None)
            done = codex(last_agent_message=notify.MARKER)
            historical = {**done, "timestamp": "2026-01-01T07:00:00Z"}
            partial = bytes_record(done)
            paths = []
            for session in ("one", "two"):
                p = day / f"rollout-{session}.jsonl"
                paths.append(p)
                p.write_bytes(bytes_record({"type": "session_meta", "payload": {**CODEX, "id": session}})
                              + bytes_record(historical) + partial[:40])
            watcher.poll()
            self.assertEqual(delivered, [])
            for p in paths:
                with p.open("ab") as stream:
                    stream.write(partial[40:])
            watcher.poll()
            watcher.poll()
            self.assertEqual(collections.Counter(x.session for x in delivered), {"one": 1, "two": 1})


class DeliveryTests(unittest.TestCase):
    def test_atomic_duplicate_suppression_across_concurrent_sessions(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"XDG_STATE_HOME": temp}):
            start = threading.Barrier(12)
            base = notify.Event("codex", "completion", "one", "/repo", "turn")
            events = [dataclasses.replace(base, session=str(i % 3)) for i in range(12)]

            def worker(event):
                start.wait()
                return event.session, notify.reserve(event)

            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
                result = collections.Counter(session for session, accepted in pool.map(worker, events)
                                             if accepted)
            self.assertEqual(result, {"0": 1, "1": 1, "2": 1})
            quota = notify.Event("codex", "usage_limit", "one", "/repo")
            self.assertTrue(notify.reserve(quota, now=100))
            self.assertFalse(notify.reserve(quota, now=200))
            self.assertTrue(notify.reserve(quota, now=2000))

    def test_project_identity_preserves_worktree_and_hostname(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "main"
            worktree = Path(temp) / "branch-worktree"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "-c", "user.name=Test", "-c",
                            "user.email=test@example.invalid", "commit", "-qm", "empty",
                            "--allow-empty"], check=True)
            subprocess.run(["git", "-C", str(root), "worktree", "add", "-qb", "test",
                            str(worktree)], check=True)
            subdir = worktree / "nested"
            subdir.mkdir()
            with patch.object(notify.socket, "gethostname", return_value="machine"):
                title, message = notify.notification(
                    notify.Event("claude", "completion", "one", str(subdir), "t", "Done"), {})
            self.assertIn("Claude Code", title)
            self.assertIn("Project: branch-worktree\nHost: machine", message)
            self.assertEqual(notify.project_name(temp), Path(temp).name)

    def test_categories_privacy_and_credentials(self):
        token, user = "A" * 30, "B" * 30
        config = {"pushover": {"token": token, "user": user},
                  "agents": {"codex": {"completion": False, "include_summary": False}}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "private"):
                notify.load_config(path)
            path.chmod(0o600)
            self.assertEqual(notify.load_config(path), config)
            event = notify.Event("codex", "completion", "one", "/repo", "turn", f"secret {token}")
            with patch.object(notify, "reserve") as reserve:
                notify.dispatch(event, path)
                reserve.assert_not_called()
            self.assertNotIn("secret", notify.notification(event, config)[1])
            message = notify.notification(event, {"pushover": config["pushover"]})[1]
            self.assertIn("[redacted]", message)
            self.assertNotIn(token, message)
            config["agents"]["codex"]["completion"] = "false"
            path.write_text(json.dumps(config))
            with self.assertRaisesRegex(ValueError, "booleans"):
                notify.load_config(path)

    def test_push_uses_post_body_with_mocked_transport(self):
        config = {"pushover": {"token": "A" * 30, "user": "B" * 30}}
        from io import BytesIO
        with patch.object(notify, "urlopen", return_value=BytesIO(b'{"status":1}')) as urlopen:
            notify.push(config, "title", "message")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.full_url, "https://api.pushover.net/1/messages.json")
        self.assertEqual(parse_qs(request.data.decode())["message"], ["message"])


if __name__ == "__main__":
    unittest.main()
