import collections
import concurrent.futures
import contextlib
import dataclasses
import datetime as dt
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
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


def codex_meta(meta=CODEX):
    return bytes_record({"type": "session_meta", "payload": meta})


def bytes_record(record):
    return json.dumps(record).encode() + b"\n"


class EventTests(unittest.TestCase):
    def test_unmarked_native_codex_stop_dispatches_once(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ), patch.object(notify, "load_config", return_value={
            "pushover": {"token": "A" * 30, "user": "B" * 30}
        }), patch.object(notify, "push") as push:
            transcript = Path(temp) / "rollout.jsonl"
            transcript.write_bytes(codex_meta() + bytes_record(codex(last_agent_message="No marker.")))
            payload = {
                "hook_event_name": "Stop", "session_id": "session-one", "turn_id": "turn-one",
                "cwd": "/work/native-project", "transcript_path": str(transcript),
                "last_assistant_message": "The requested work is blocked pending your decision.",
            }
            with patch.object(notify, "notification", return_value=("title", "message")):
                event = notify.resolve_codex_stop(payload, timeout=0)
                self.assertEqual(event.summary, payload["last_assistant_message"])
                notify.dispatch(event, Path(temp) / "unused.json")
                notify.dispatch(notify.resolve_codex_stop(payload, timeout=0),
                                Path(temp) / "unused.json")
            push.assert_called_once_with(
                {"pushover": {"token": "A" * 30, "user": "B" * 30}},
                "title", "message",
            )

    def test_codex_rollout_watcher_is_quota_only_with_or_without_marker(self):
        for message in ("Ordinary completion.", "Ordinary completion.\n" + notify.MARKER):
            with self.subTest(message=message):
                self.assertIsNone(notify.codex_event(CODEX, codex(last_agent_message=message)))
        for item in (
            codex("task_started", last_agent_message=notify.MARKER),
            codex("agent_message", last_agent_message=notify.MARKER),
            codex("turn_aborted", last_agent_message=notify.MARKER),
            codex(last_agent_message="Ordinary completion."),
            codex(last_agent_message=notify.MARKER, error={"codex_error_info": "other"}),
            codex(last_agent_message=notify.MARKER, root_turn_id="parent"),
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

    def test_codex_stop_suppresses_retryable_terminal_error(self):
        with tempfile.TemporaryDirectory() as temp:
            transcript = Path(temp) / "rollout.jsonl"
            retryable = codex(error={"codex_error_info": "rate_limit_exceeded",
                                     "message": "Retry after a short delay."})
            transcript.write_bytes(codex_meta() + bytes_record(retryable))
            event = notify.resolve_codex_stop({
                "hook_event_name": "Stop", "session_id": CODEX["id"], "turn_id": "turn-one",
                "cwd": CODEX["cwd"], "transcript_path": str(transcript),
                "last_assistant_message": "Try again shortly.",
            }, timeout=0)
            self.assertIsNone(event)

    def test_codex_stop_resolves_quota_written_after_hook_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            transcript = Path(temp) / "sessions" / "rollout-test.jsonl"
            transcript.parent.mkdir()
            transcript.write_bytes(bytes_record({
                "type": "session_meta", "payload": {**CODEX},
            }) + bytes_record(codex("task_started")))
            stop = {"hook_event_name": "Stop", "session_id": CODEX["id"], "turn_id": "turn-one",
                    "cwd": CODEX["cwd"], "transcript_path": str(transcript),
                    "last_assistant_message": "Usage limit reached."}
            error_record = codex(error={"codex_error_info": "usage_limit_exceeded",
                                        "message": CODEX_QUOTA})
            resolved = []

            def finish_after_stop():
                resolved.append(notify.resolve_codex_stop(stop, timeout=2))

            worker = threading.Thread(target=finish_after_stop)
            worker.start()
            time.sleep(0.1)
            with transcript.open("ab") as stream:
                stream.write(bytes_record(error_record))
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())
            event = resolved[0]
            self.assertEqual((event.category, event.session, event.identity),
                             ("usage_limit", CODEX["id"], "turn-one"))
            with patch.object(notify, "load_config", return_value={
                "pushover": {"token": "A" * 30, "user": "B" * 30}
            }), patch.object(notify, "notification", return_value=("title", "message")), \
                    patch.object(notify, "push") as push:
                notify.dispatch(event, Path(temp) / "unused.json")
                notify.dispatch(notify.codex_event(CODEX, error_record), Path(temp) / "unused.json")
                push.assert_called_once()

    def test_codex_stop_missing_or_mismatched_terminal_never_preempts_quota(self):
        with tempfile.TemporaryDirectory() as temp:
            transcript = Path(temp) / "rollout.jsonl"
            stop = {"hook_event_name": "Stop", "session_id": CODEX["id"],
                    "turn_id": "turn-one", "cwd": CODEX["cwd"],
                    "transcript_path": str(transcript)}
            normal = bytes_record(codex())
            for data in (codex_meta() + normal[:-1],
                         codex_meta({**CODEX, "id": "another"}) + normal,
                         codex_meta() + bytes_record(codex(turn_id="another")),
                         codex_meta() + bytes_record(codex("turn_aborted"))):
                transcript.write_bytes(data)
                self.assertIsNone(notify.resolve_codex_stop(stop, timeout=0))
            self.assertEqual(notify.resolve_codex_stop({**stop, "transcript_path": None}).category,
                             "completion")

    def test_codex_hook_launch_failure_is_nonblocking(self):
        with patch.object(notify.sys, "stdin") as stdin, \
                patch.object(notify.subprocess, "Popen", side_effect=OSError), \
                patch.object(notify.sys, "stderr") as stderr:
            stdin.buffer.read.return_value = bytes_record({
                "hook_event_name": "Stop", "session_id": CODEX["id"],
                "turn_id": "turn-one", "cwd": CODEX["cwd"],
            })
            notify.codex_stop(Path("/missing.json"))
            self.assertTrue(stderr.write.called)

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
        for notification in ("idle_prompt", "auth_success",
                             "agent_needs_input", "agent_completed",
                             "quota_auto_resume_fired", "elicitation_complete"):
            self.assertIsNone(notify.claude_event(claude(
                "Notification", notification_type=notification,
            )))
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

    def test_claude_agent_type_alone_keeps_main_session_events(self):
        marked = "The assignment is finished.\n" + notify.MARKER
        completion = notify.claude_event(claude(
            "Stop", agent_type="reviewer", last_assistant_message=marked, turn_id="turn",
        ))
        quota = notify.claude_event(claude(
            "StopFailure", agent_type="reviewer", error="rate_limit",
            last_assistant_message=CLAUDE_QUOTA,
        ))
        permission = notify.claude_event(claude(
            "Notification", agent_type="reviewer", notification_type="permission_prompt",
            prompt_id="prompt-one",
        ))
        self.assertEqual(completion.category, "completion")
        self.assertEqual(quota.category, "usage_limit")
        self.assertEqual(permission.category, "owner_intervention")
        for child in (
            {"agent_id": "child-id"},
            {"is_sidechain": True},
            {"teammate_name": "teammate"},
            {"transcript_path": "/tmp/project/subagents/child.jsonl"},
        ):
            with self.subTest(child=child):
                event = notify.claude_event(claude(
                    "Notification", notification_type="permission_prompt", **child,
                ))
                self.assertIsNone(event)

    def test_claude_owner_intervention_notifications_are_structured_and_private(self):
        permission = claude(
            "Notification", notification_type="permission_prompt", prompt_id="prompt-1",
            message="private tool and path details", title="private title",
        )
        result = notify.claude_event(permission)
        self.assertEqual(result.category, "owner_intervention")
        self.assertEqual(result.identity, "prompt:permission_prompt:prompt-1")
        self.assertTrue(result.retry_async)
        title, body = notify.notification(result, {})
        self.assertIn("Owner action needed", title)
        self.assertIn("Claude Code is waiting for your decision or answer.", body)
        self.assertNotIn("private tool", body)
        self.assertNotIn("private title", body)

        form = notify.claude_event(claude(
            "Notification", notification_type="elicitation_dialog", prompt_id="prompt-2",
            message="private form contents",
        ))
        url = notify.claude_event(claude(
            "Notification", notification_type="elicitation_url_dialog", prompt_id="prompt-3",
            message="https://private.example/login?token=secret",
        ))
        self.assertIn("MCP server", form.intervention)
        self.assertIn("browser-based", url.intervention)
        for event in (form, url):
            title, body = notify.notification(event, {})
            self.assertNotIn("private form contents", body)
            self.assertNotIn("private.example", body)
            self.assertNotIn("secret", body)

    def test_claude_owner_intervention_terminal_auth_failures_only(self):
        for error in ("authentication_failed", "oauth_org_not_allowed",
                      "account_on_hold", "cloud_credential_error"):
            with self.subTest(error=error):
                result = notify.claude_event(claude(
                    "StopFailure", error=error, prompt_id="prompt-auth",
                    last_assistant_message="private API error details",
                ))
                self.assertEqual(result.category, "owner_intervention")
                self.assertEqual(result.identity, "prompt:prompt-auth")
                self.assertFalse(result.retry_async)
                self.assertNotIn("private API error details", notify.notification(result, {})[1])
        for error in ("rate_limit", "server_error", "invalid_request", "unknown"):
            with self.subTest(error=error):
                self.assertIsNone(notify.claude_event(claude("StopFailure", error=error)))
        self.assertIsNone(notify.claude_event(claude(
            "StopFailure", error={"malformed": "failure type"},
        )))

    def test_claude_owner_intervention_rejects_nonblocking_and_incomplete_events(self):
        for payload in (
            claude("PermissionRequest", tool_name="Bash", tool_input={"command": "x"},
                   permission_mode="default"),
            claude("PermissionRequest", tool_name="Bash"),
            claude("PermissionRequest", tool_input={"command": "x"}),
            claude("PreToolUse", tool_name="AskUserQuestion",
                   tool_input={"questions": [{"question": "Need a clarification"}]}),
            claude("Elicitation", mode="form", message="x"),
            claude("Notification", notification_type="idle_prompt"),
            claude("Notification", notification_type="agent_needs_input"),
            claude("Notification", notification_type="elicitation_complete"),
            claude("Notification", notification_type="unknown"),
            claude("Stop", last_assistant_message="I need a decision."),
            claude("UserPromptSubmit", prompt="Please clarify"),
        ):
            with self.subTest(payload=payload):
                self.assertIsNone(notify.claude_event(payload))
        self.assertIsNone(notify.claude_event(claude(
            "PermissionRequest", tool_name="Bash", tool_input={"command": "x"},
            agent_id="child-agent",
        )))
        self.assertIsNone(notify.claude_event(claude(
            "Notification", notification_type="permission_prompt",
            agent_id="child-agent", agent_type="subagent",
        )))

    def test_owner_intervention_episode_identity_deduplicates_and_reopens(self):
        first = notify.claude_event(claude(
            "Notification", notification_type="permission_prompt", prompt_id="prompt-one",
        ))
        duplicate = notify.claude_event(claude(
            "Notification", notification_type="permission_prompt", prompt_id="prompt-one",
        ))
        distinct = notify.claude_event(claude(
            "Notification", notification_type="permission_prompt", prompt_id="prompt-two",
        ))
        distinct_type = notify.claude_event(claude(
            "Notification", notification_type="elicitation_dialog", prompt_id="prompt-one",
        ))
        unidentified = notify.claude_event(claude(
            "Notification", notification_type="permission_prompt",
        ))
        unidentified_duplicate = notify.claude_event(claude(
            "Notification", notification_type="permission_prompt",
        ))
        self.assertEqual(first.identity, duplicate.identity)
        self.assertNotEqual(first.identity, distinct.identity)
        self.assertNotEqual(first.identity, distinct_type.identity)
        self.assertEqual(unidentified.identity, unidentified_duplicate.identity)
        self.assertTrue(unidentified.identity.startswith("fallback:"))
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            now = 1_000_000
            self.assertTrue(notify.reserve(first, now))
            self.assertFalse(notify.reserve(duplicate, now))
            self.assertTrue(notify.reserve(distinct, now))
            self.assertTrue(notify.reserve(distinct_type, now))
            self.assertTrue(notify.reserve(unidentified, now))
            self.assertFalse(notify.reserve(unidentified_duplicate, now))
            self.assertTrue(notify.reserve(unidentified_duplicate, now + 1800))
            self.assertFalse(notify.reserve(first, now + notify.DAYS_30 - 1))
            self.assertTrue(notify.reserve(first, now + notify.DAYS_30))
            stored = (notify.state_path() / "events.sqlite").read_bytes()
            self.assertNotIn(b"prompt-one", stored)
            self.assertNotIn(b"permission_prompt", stored)

    def test_owner_intervention_is_opt_in_for_existing_configuration(self):
        config = {"agents": {"claude": {"completion": True, "usage_limit": True}}}
        self.assertFalse(notify.enabled(config, "claude", "owner_intervention"))
        self.assertTrue(notify.enabled(config, "claude", "completion"))
        self.assertTrue(notify.enabled(
            {"agents": {"claude": {"owner_intervention": True}}},
            "claude", "owner_intervention",
        ))
        event = notify.Event("claude", "owner_intervention", "session", "/project")
        with patch.object(notify, "load_config", return_value=config), \
                patch.object(notify, "reserve") as reserve, \
                patch.object(notify, "push") as push:
            notify.dispatch(event, Path("unused"))
            reserve.assert_not_called()
            push.assert_not_called()

    def test_owner_intervention_dispatches_once_when_enabled(self):
        config = {
            "pushover": {"token": "A" * 30, "user": "B" * 30},
            "agents": {"claude": {"owner_intervention": True}},
        }
        event = notify.Event(
            "claude", "owner_intervention", "session-one", "/work/project",
            "prompt:permission_prompt:prompt-1", intervention="safe summary",
        )
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            with patch.object(notify, "notification",
                              return_value=("Claude Code · Owner action needed", "safe summary")), \
                    patch.object(notify, "push") as push:
                notify.dispatch(event, path)
                notify.dispatch(event, path)
            push.assert_called_once_with(
                config, "Claude Code · Owner action needed", "safe summary",
                cooperative=True,
            )

    def test_owner_intervention_only_releases_definite_delivery_failures(self):
        config = {
            "pushover": {"token": "A" * 30, "user": "B" * 30},
            "agents": {"claude": {"owner_intervention": True}},
        }
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            for error in (
                URLError(notify.DeliveryConnectionFailed("connection failed before send")),
                notify.DeliveryRejected("provider rejected"),
                HTTPError("https://api.pushover.net", 401, "unauthorized", None, None),
            ):
                event = notify.Event(
                    "claude", "owner_intervention", "session", "/project",
                    f"prompt:{type(error).__name__}", intervention="safe summary",
                )
                with patch.object(notify, "notification",
                                  return_value=("title", "safe summary")), \
                        patch.object(notify, "push", side_effect=error) as push:
                    with self.assertRaises(type(error)):
                        notify.dispatch(event, path)
                    push.side_effect = None
                    notify.dispatch(event, path)
                    self.assertEqual(push.call_count, 2)

            ambiguous = notify.Event(
                "claude", "owner_intervention", "session", "/project",
                "prompt:ambiguous", intervention="safe summary",
            )
            with patch.object(notify, "notification",
                              return_value=("title", "safe summary")), \
                    patch.object(notify, "push", side_effect=URLError("private token")) as push:
                with self.assertRaises(URLError):
                    notify.dispatch(ambiguous, path)
                notify.dispatch(ambiguous, path)
                push.assert_called_once()

    def test_interactive_owner_retries_connection_setup_and_holds_one_reservation(self):
        config = {
            "pushover": {"token": "A" * 30, "user": "B" * 30},
            "agents": {"claude": {"owner_intervention": True}},
        }
        event = notify.Event(
            "claude", "owner_intervention", "session", "/project",
            "prompt:permission_prompt:private-prompt-id",
            intervention="safe summary", retry_async=True,
        )
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)

            def during_backoff(delay):
                self.assertEqual(delay, 15)
                self.assertFalse(notify.reserve(event))
                notify.dispatch(event, path)

            with patch.object(notify, "notification", return_value=("title", "safe summary")), \
                    patch.object(notify, "push", side_effect=[
                        URLError(notify.DeliveryConnectionFailed("private transport detail")),
                        None,
                    ]) as push, \
                    patch.object(notify.time, "sleep", side_effect=during_backoff) as sleep:
                notify.dispatch(event, path)
            self.assertEqual(push.call_count, 2)
            sleep.assert_called_once_with(15)

    def test_interactive_owner_exhaustion_releases_and_records_safe_diagnostics(self):
        config = {
            "pushover": {"token": "A" * 30, "user": "B" * 30},
            "agents": {"claude": {"owner_intervention": True}},
        }
        event = notify.Event(
            "claude", "owner_intervention", "session", "/project",
            "prompt:permission_prompt:private-prompt-id",
            intervention="safe summary", retry_async=True,
        )
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            failure = URLError(notify.DeliveryConnectionFailed("private transport detail"))
            with patch.object(notify, "notification", return_value=("title", "safe summary")), \
                    patch.object(notify, "push", side_effect=[failure] * 3) as push, \
                    patch.object(notify.time, "sleep") as sleep:
                with self.assertRaises(URLError):
                    notify.dispatch(event, path)
            self.assertEqual(push.call_count, 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [15, 30])
            self.assertTrue(notify.reserve(event))

            diagnostic = notify.state_path() / notify.OWNER_FAILURES_FILE
            self.assertEqual(stat.S_IMODE(notify.state_path().stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(diagnostic.stat().st_mode), 0o600)
            records = [json.loads(line) for line in diagnostic.read_text().splitlines()]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["failure"], "connection_exhausted")
            self.assertEqual(records[0]["attempts"], 3)
            self.assertEqual(records[0]["source"], "interactive")
            self.assertEqual(
                set(records[0]),
                {"timestamp", "category", "source", "failure", "attempts"},
            )
            self.assertNotIn("private-prompt-id", diagnostic.read_text())
            self.assertNotIn("private transport detail", diagnostic.read_text())

    def test_interactive_owner_retry_budget_prevents_late_attempt(self):
        config = {
            "pushover": {"token": "A" * 30, "user": "B" * 30},
            "agents": {"claude": {"owner_intervention": True}},
        }
        event = notify.Event(
            "claude", "owner_intervention", "session", "/project",
            "prompt:budget", retry_async=True,
        )
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            failure = URLError(notify.DeliveryConnectionFailed("connect failed"))
            with patch.object(notify, "notification", return_value=("title", "body")), \
                    patch.object(notify, "push", side_effect=failure) as push, \
                    patch.object(notify.time, "sleep") as sleep, \
                    patch.object(notify.time, "monotonic", side_effect=[0, 0, 61]):
                with self.assertRaises(URLError):
                    notify.dispatch(event, path)
            push.assert_called_once()
            sleep.assert_called_once_with(15)
            self.assertTrue(notify.reserve(event))
            record = json.loads(
                (notify.state_path() / notify.OWNER_FAILURES_FILE).read_text().splitlines()[0]
            )
            self.assertEqual(record["attempts"], 1)

    def test_owner_delivery_does_not_retry_ambiguous_rejected_or_terminal_failures(self):
        config = {
            "pushover": {"token": "A" * 30, "user": "B" * 30},
            "agents": {"claude": {"owner_intervention": True}},
        }
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            cases = (
                (
                    "ambiguous",
                    notify.Event(
                        "claude", "owner_intervention", "session", "/project",
                        "prompt:ambiguous", retry_async=True,
                    ),
                    URLError("response read failed"),
                    False,
                ),
                (
                    "server-error",
                    notify.Event(
                        "claude", "owner_intervention", "session", "/project",
                        "prompt:server-error", retry_async=True,
                    ),
                    HTTPError("https://api.pushover.net", 503, "unavailable", None, None),
                    False,
                ),
                (
                    "malformed-response",
                    notify.Event(
                        "claude", "owner_intervention", "session", "/project",
                        "prompt:malformed", retry_async=True,
                    ),
                    ValueError("private malformed response"),
                    False,
                ),
                (
                    "terminal",
                    notify.Event(
                        "claude", "owner_intervention", "session", "/project",
                        "prompt:terminal",
                    ),
                    URLError(notify.DeliveryConnectionFailed("connect failed")),
                    True,
                ),
                (
                    "rejected",
                    notify.Event(
                        "claude", "owner_intervention", "session", "/project",
                        "prompt:rejected", retry_async=True,
                    ),
                    notify.DeliveryRejected("provider rejected"),
                    True,
                ),
            )
            for name, event, failure, released in cases:
                with self.subTest(name=name), \
                        patch.object(notify, "notification", return_value=("title", "body")), \
                        patch.object(notify, "push", side_effect=failure) as push, \
                        patch.object(notify.time, "sleep") as sleep:
                    with self.assertRaises(type(failure)):
                        notify.dispatch(event, path)
                    push.assert_called_once()
                    sleep.assert_not_called()
                    self.assertEqual(notify.reserve(event), released)

    def test_interactive_owner_retains_reservation_after_later_ambiguous_result(self):
        config = {
            "pushover": {"token": "A" * 30, "user": "B" * 30},
            "agents": {"claude": {"owner_intervention": True}},
        }
        event = notify.Event(
            "claude", "owner_intervention", "session", "/project",
            "prompt:late-ambiguous", retry_async=True,
        )
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            connection_error = URLError(notify.DeliveryConnectionFailed("connect failed"))
            ambiguous_error = URLError("response read failed")
            with patch.object(notify, "notification", return_value=("title", "body")), \
                    patch.object(notify, "push",
                                 side_effect=[connection_error, ambiguous_error]) as push, \
                    patch.object(notify.time, "sleep") as sleep:
                with self.assertRaises(URLError):
                    notify.dispatch(event, path)
            self.assertEqual(push.call_count, 2)
            sleep.assert_called_once_with(15)
            self.assertFalse(notify.reserve(event))
            record = json.loads(
                (notify.state_path() / notify.OWNER_FAILURES_FILE).read_text().splitlines()[0]
            )
            self.assertEqual(record["failure"], "unknown_outcome")
            self.assertEqual(record["attempts"], 2)

    def test_non_owner_delivery_keeps_single_attempt_behavior(self):
        config = {"pushover": {"token": "A" * 30, "user": "B" * 30}}
        event = notify.Event("claude", "completion", "session", "/project", "turn")
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            failure = URLError(notify.DeliveryConnectionFailed("connect failed"))
            with patch.object(notify, "notification", return_value=("title", "body")), \
                    patch.object(notify, "push", side_effect=failure) as push, \
                    patch.object(notify.time, "sleep") as sleep:
                with self.assertRaises(URLError):
                    notify.dispatch(event, path)
            push.assert_called_once_with(config, "title", "body")
            sleep.assert_not_called()
            self.assertFalse(notify.reserve(event))

    def test_owner_failure_diagnostic_retention_and_write_failure_are_safe(self):
        event = notify.Event(
            "claude", "owner_intervention", "session", "/project",
            "prompt:do-not-persist-this",
            retry_async=True,
        )
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ), patch.object(notify, "MAX_OWNER_FAILURE_LINES", 3), \
                patch.object(notify, "MAX_OWNER_FAILURE_BYTES", 4096):
            for attempt in range(7):
                notify.record_owner_failure(event, "unknown_outcome", attempt)
            diagnostic = notify.state_path() / notify.OWNER_FAILURES_FILE
            self.assertEqual(len(diagnostic.read_text().splitlines()), 3)
            self.assertEqual(json.loads(diagnostic.read_text().splitlines()[-1])["attempts"], 6)
            self.assertNotIn("do-not-persist-this", diagnostic.read_text())

        config = {
            "pushover": {"token": "A" * 30, "user": "B" * 30},
            "agents": {"claude": {"owner_intervention": True}},
        }
        failed = notify.Event(
            "claude", "owner_intervention", "session", "/project",
            "prompt:private-prompt", retry_async=True,
        )
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            connection_error = URLError(notify.DeliveryConnectionFailed("private detail"))
            stderr = io.StringIO()
            with patch.object(notify, "notification", return_value=("title", "body")), \
                    patch.object(notify, "push", side_effect=[connection_error] * 3), \
                    patch.object(notify.time, "sleep"), \
                    patch.object(notify.tempfile, "NamedTemporaryFile",
                                 side_effect=OSError("private filesystem detail")), \
                    contextlib.redirect_stderr(stderr):
                notify.guarded_dispatch(failed, path)
            self.assertTrue(notify.reserve(failed))
            self.assertNotIn("private detail", stderr.getvalue())
            self.assertNotIn("private filesystem detail", stderr.getvalue())

    def test_owner_failure_diagnostic_is_bounded_by_bytes(self):
        event = notify.Event(
            "claude", "owner_intervention", "session", "/project",
            retry_async=True,
        )
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ), patch.object(notify, "MAX_OWNER_FAILURE_LINES", 500), \
                patch.object(notify, "MAX_OWNER_FAILURE_BYTES", 300):
            for attempt in range(10):
                notify.record_owner_failure(event, "unknown_outcome", attempt)
            diagnostic = notify.state_path() / notify.OWNER_FAILURES_FILE
            self.assertLessEqual(diagnostic.stat().st_size, 300)
            self.assertGreater(len(diagnostic.read_text().splitlines()), 0)

    def test_claude_hook_adapter_dispatches_waited_notification_once(self):
        config = {
            "pushover": {"token": "A" * 30, "user": "B" * 30},
            "agents": {"claude": {"owner_intervention": True}},
        }
        payload = claude(
            "Notification", notification_type="permission_prompt", prompt_id="prompt-1",
            agent_type="reviewer", message="private tool details",
        )
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            output, errors = io.StringIO(), io.StringIO()
            with patch.object(notify, "claude_cli_process", return_value=True), \
                    patch.object(notify, "push") as push, \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                for _ in range(2):
                    with patch.object(
                        notify.sys, "stdin",
                        types.SimpleNamespace(buffer=io.BytesIO(bytes_record(payload))),
                    ):
                        notify.hook(path)
            push.assert_called_once()
            self.assertTrue(push.call_args.kwargs["cooperative"])
            self.assertNotIn("private tool details", str(push.call_args))
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(errors.getvalue(), "")

    def test_claude_hook_opt_out_and_failed_delivery_are_private(self):
        disabled = {"agents": {"claude": {"owner_intervention": False}}}
        enabled = {
            "pushover": {"token": "A" * 30, "user": "B" * 30},
            "agents": {"claude": {"owner_intervention": True}},
        }
        payload = claude(
            "Notification", notification_type="permission_prompt", prompt_id="prompt-1",
        )
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"XDG_STATE_HOME": temp}
        ):
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(disabled))
            path.chmod(0o600)
            with patch.object(notify, "claude_cli_process", return_value=True), \
                    patch.object(notify, "push") as push, \
                    patch.object(
                        notify.sys, "stdin",
                        types.SimpleNamespace(buffer=io.BytesIO(bytes_record(payload))),
                    ):
                notify.hook(path)
            push.assert_not_called()
            self.assertFalse(notify.state_path().exists())

            path.write_text(json.dumps(enabled))
            path.chmod(0o600)
            errors = io.StringIO()
            with patch.object(notify, "claude_cli_process", return_value=True), \
                    patch.object(notify, "push", side_effect=URLError("private token")) as push, \
                    contextlib.redirect_stderr(errors):
                for _ in range(2):
                    with patch.object(
                        notify.sys, "stdin",
                        types.SimpleNamespace(buffer=io.BytesIO(bytes_record(payload))),
                    ):
                        notify.hook(path)
            push.assert_called_once()
            self.assertIn("provider outcome is unknown", errors.getvalue())
            self.assertNotIn("private token", errors.getvalue())

    def test_claude_main_agent_type_injects_instruction_and_sdk_print_are_excluded(self):
        config = {"agents": {"claude": {"completion": True}}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            output = io.StringIO()
            payload = claude("UserPromptSubmit", agent_type="reviewer")
            with patch.object(notify, "claude_cli_process", return_value=True), \
                    patch.object(
                        notify.sys, "stdin",
                        types.SimpleNamespace(buffer=io.BytesIO(bytes_record(payload))),
                    ), contextlib.redirect_stdout(output):
                notify.hook(path)
            self.assertIn(notify.MARKER, json.loads(output.getvalue())[
                "hookSpecificOutput"]["additionalContext"])

            for entrypoint in ("sdk-ts", "cli"):
                with self.subTest(entrypoint=entrypoint), contextlib.ExitStack() as stack:
                    stack.enter_context(patch.dict(
                        os.environ, {"CLAUDE_CODE_ENTRYPOINT": entrypoint},
                    ))
                    if entrypoint == "cli":
                        stack.enter_context(patch.object(notify.os, "getppid", return_value=42))
                        stack.enter_context(patch.object(
                            Path, "read_bytes", return_value=b"/usr/bin/claude\0-p\0",
                        ))
                        stack.enter_context(patch.object(Path, "read_text", return_value="claude"))
                    dispatch = stack.enter_context(patch.object(notify, "guarded_dispatch"))
                    stack.enter_context(patch.object(
                        notify.sys, "stdin",
                        types.SimpleNamespace(buffer=io.BytesIO(bytes_record(claude(
                            "Notification", notification_type="permission_prompt",
                        )))),
                    ))
                    notify.hook(path)
                    dispatch.assert_not_called()

    def test_codex_owner_intervention_setting_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            path.write_text(json.dumps({
                "agents": {"codex": {"owner_intervention": True}},
            }))
            path.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "agents.codex.owner_intervention"):
                notify.load_config(path, require_credentials=False)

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
            done = codex(last_agent_message="Finished without a marker.")
            historical = {**codex(error={"codex_error_info": "usage_limit_exceeded",
                                         "message": CODEX_QUOTA}),
                          "timestamp": "2026-01-01T07:00:00Z"}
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
                    stream.write(partial[40:] + bytes_record(codex(
                        last_agent_message="Finished with marker.\n" + notify.MARKER,
                        turn_id="turn-two", root_turn_id="turn-two")))
            watcher.poll()
            watcher.poll()
            self.assertEqual(delivered, [])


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

    def test_cooperative_push_passes_the_socket_timeout(self):
        config = {"pushover": {"token": "A" * 30, "user": "B" * 30}}
        opener = MagicMock()
        opener.open.return_value = io.BytesIO(b'{"status":1}')
        with patch.object(notify, "build_opener", return_value=opener):
            notify.push(config, "title", "message", cooperative=True)
        opener.open.assert_called_once()
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 5)


if __name__ == "__main__":
    unittest.main()
