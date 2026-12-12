#!/usr/bin/python3 -I
"""Agent lifecycle adapters, a Codex quota rollout consumer, and Pushover delivery."""
import argparse
from contextlib import closing, contextmanager
import datetime as dt
import errno
import fcntl
import hashlib
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import re
import queue
import shutil
import selectors
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

AGENTS = ("codex", "claude")
NAMES = {"codex": "Codex", "claude": "Claude Code"}
CATEGORIES = ("completion", "usage_limit", "owner_intervention")
CLAUDE_HOOKS = {
    "UserPromptSubmit": ((None, False, 20),),
    "Stop": ((None, False, 20),),
    "StopFailure": ((None, False, 20),),
    "Notification": (
        ("permission_prompt", True, 75),
        ("elicitation_dialog", True, 75),
        ("elicitation_url_dialog", True, 75),
    ),
}
CLAUDE_LEGACY_HOOKS = ("PermissionRequest", "Elicitation", "PreToolUse")
OWNER_RETRY_DELAYS = (15, 30)
OWNER_RETRY_BUDGET = 60
OWNER_FAILURES_FILE = "owner-intervention-failures.jsonl"
MAX_OWNER_FAILURE_LINES = 500
MAX_OWNER_FAILURE_BYTES = 256 * 1024
MARKER = "[[agent-notify:complete]]"
INSTRUCTION = (
    "For the local assignment notification, append the following exact standalone "
    "line at the very end of your user-facing final answer only when the user's "
    "entire assignment is complete and you are returning control. Omit the line "
    "for progress, questions, suggested plans, partial work, blocked or paused "
    "assignments, and subtask or subagent results. If using a goal, finish the "
    "goal before using the line. Keep your usual summary above it.\n\n" + MARKER
)
MAX_RECORD = 4 * 1024 * 1024
DAYS_30 = 30 * 86400
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CLOCK = r"\d{1,2}:\d{2}\s*(?:[ap]m)?"
DATE = r"(?:[A-Z][a-z]{2,8}\s+\d{1,2}(?:st|nd|rd|th)?(?:,\s*\d{4})?\s+)?"
ZONE = r"(?:\s*\([A-Za-z_]+(?:/[A-Za-z_+\-]+)*\))?"
CLAUDE_QUOTA = re.compile(
    r"^(?:API Error:\s*)?(?:You(?:'ve| have) hit your "
    r"(?:[\d-]+\s*hour|daily|weekly|monthly|session|usage|[\w.-]+\s+weekly)\s+limit\b"
    r"|(?:Your )?credit balance is too low\b"
    r"|(?:You(?:'re| are) )?out of (?:extra usage|credits)\b)",
    re.IGNORECASE,
)


def xdg(key, default):
    value = os.environ.get(key)
    return Path(value) if value and Path(value).is_absolute() else Path.home() / default


def config_path():
    return xdg("XDG_CONFIG_HOME", ".config") / "agent-notify/config.json"


def state_path():
    return xdg("XDG_STATE_HOME", ".local/state") / "agent-notify"


def clean(value):
    return ANSI.sub("", value).replace("’", "'").strip() if isinstance(value, str) else ""


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def load_config(path, require_credentials=True, *, validate_agents=True):
    with path.open(encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise ValueError("configuration must be owned by this user and private (chmod 600)")
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError("configuration must be a JSON object")
    credentials = object_or_empty(data.get("pushover"))
    if require_credentials and any(
        not isinstance(credentials.get(key), str)
        or not re.fullmatch(r"[A-Za-z0-9]{30}", credentials[key])
        for key in ("token", "user")
    ):
        raise ValueError("set both Pushover keys in the private configuration")
    if not validate_agents:
        return data
    settings = data.get("agents", {})
    if not isinstance(settings, dict) or settings.keys() - set(AGENTS):
        raise ValueError("agents must contain only codex and claude settings")
    for agent, settings_by_agent in settings.items():
        if not isinstance(settings_by_agent, dict):
            raise ValueError("agent category and summary settings must be booleans")
        if agent == "codex" and "owner_intervention" in settings_by_agent:
            raise ValueError("agents.codex.owner_intervention is unsupported; use agents.claude")
        if (settings_by_agent.keys() - {*CATEGORIES, "include_summary"}
                or any(type(value) is not bool for value in settings_by_agent.values())):
            raise ValueError("agent category and summary settings must be booleans")
    return data


def enabled(config, agent, setting):
    default = setting != "owner_intervention"
    return config.get("agents", {}).get(agent, {}).get(setting, default)


@dataclass(frozen=True)
class Event:
    agent: str
    category: str
    session: str
    cwd: str
    identity: str = ""
    summary: str = ""
    reset: str = ""
    intervention: str = ""
    retry_async: bool = False


def completion_summary(message):
    lines = clean(message).splitlines()
    if lines and lines[-1] == MARKER:
        return " ".join(" ".join(lines[:-1]).split())
    return None


def reset_time(details, message, agent):
    details = object_or_empty(details)
    for key in ("resets_at", "reset_at", "reset_time"):
        value = details.get(key)
        try:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()
            if isinstance(value, str):
                parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
                return parsed.isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    prefix = r"\bresets\s+(?:at\s+)?" if agent == "claude" else r"\btry again at\s+"
    match = re.search(prefix + "(" + DATE + CLOCK + ZONE + r")(?=$|[\s.,;)])",
                      clean(message), re.IGNORECASE)
    return match[1] if match else ""


def intervention(message, reset, details):
    text = clean(message).lower()
    if object_or_empty(details).get("requires_credits") is True or re.search(
        r"credit balance is too low|out of (?:extra usage|credits)|insufficient credits", text
    ):
        return "Add credits or have the account owner adjust billing."
    if "contact your" in text and ("admin" in text or "owner" in text):
        return "Contact the workspace administrator or owner."
    if "purchase more credits" in text:
        return "Credits can restore access sooner." if reset else "Purchase more credits to continue."
    if reset:
        return "Wait for the reset."
    return ""


def quota_event(agent, session, cwd, details, error_text):
    reset = reset_time(details, error_text, agent)
    return Event(agent, "usage_limit", session, cwd, reset=reset,
                 intervention=intervention(error_text, reset, details))


def claude_main(payload):
    path = clean(payload.get("transcript_path"))
    return (bool(clean(payload.get("session_id"))) and not any(payload.get(key) for key in (
        "agent_id", "agent_transcript_path", "parent_session_id", "is_sidechain",
        "teammate_name", "is_subprocess",
    )) and "subagents" not in Path(path).parts)


AUTH_FAILURES = {
    "authentication_failed": "Claude Code could not authenticate. Sign in again to continue.",
    "oauth_org_not_allowed": "Claude Code needs access restored for this organization.",
    "account_on_hold": "The Claude account is on hold; its owner or administrator must act.",
    "cloud_credential_error": "Claude Code could not access its cloud-provider credentials.",
}
CLAUDE_WAIT_NOTIFICATIONS = {
    "permission_prompt": "Claude Code is waiting for your decision or answer.",
    "elicitation_dialog": "Claude Code is waiting for input from an MCP server.",
    "elicitation_url_dialog": "Claude Code is waiting for a browser-based MCP input step.",
}


def claude_event(payload):
    if not claude_main(payload):
        return None
    kind = payload.get("hook_event_name")
    session = clean(payload.get("session_id"))
    cwd = clean(payload.get("cwd"))
    if kind == "StopFailure":
        error = payload.get("error")
        details = payload.get("error_details")
        fields = object_or_empty(details)
        message = clean(payload.get("last_assistant_message"))
        evidence = [message, clean(details), clean(fields.get("message"))]
        quota_codes = {"usage_limit_reached", "usage_limit_exceeded", "insufficient_credits"}
        code = clean(fields.get("code"))
        if error in ("rate_limit", "billing_error") and (
            code in quota_codes or any(CLAUDE_QUOTA.match(value) for value in evidence)
        ):
            if code == "insufficient_credits":
                fields = {**fields, "requires_credits": True}
            return quota_event("claude", session, cwd, fields, " ".join(evidence))
        auth_message = AUTH_FAILURES.get(error) if isinstance(error, str) else None
        if auth_message:
            turn = clean(payload.get("turn_id")) or clean(payload.get("prompt_id"))
            if turn:
                identity = f"prompt:{turn}"
            else:
                transcript_identity = claude_identity(payload)
                if (transcript_identity
                        and transcript_identity != clean(payload.get("last_assistant_message"))):
                    identity = f"prompt:{transcript_identity}"
                else:
                    fallback = hashlib.sha256(json.dumps(
                        [error, clean(payload.get("last_assistant_message"))],
                        ensure_ascii=False,
                    ).encode()).hexdigest()
                    identity = f"fallback:stopfailure:{fallback}"
            return Event("claude", "owner_intervention", session, cwd,
                         identity, intervention=auth_message)
    if kind == "Notification":
        notification_type = clean(payload.get("notification_type"))
        message = CLAUDE_WAIT_NOTIFICATIONS.get(notification_type)
        if not message:
            return None
        prompt_id = clean(payload.get("prompt_id"))
        identity = (f"prompt:{notification_type}:{prompt_id}" if prompt_id
                    else f"fallback:notification:{notification_type}")
        return Event("claude", "owner_intervention", session, cwd, identity,
                     intervention=message, retry_async=True)
    if kind == "Stop" and not payload.get("background_tasks") and not payload.get("session_crons"):
        summary = completion_summary(payload.get("last_assistant_message"))
        if summary is not None:
            identity = clean(payload.get("turn_id")) or claude_identity(payload)
            return Event("claude", "completion", session, cwd, identity, summary)
    return None


def claude_identity(payload):
    """Use the last real user prompt as a fallback when the hook has no turn ID."""
    path = clean(payload.get("transcript_path"))
    if path:
        try:
            with Path(path).open("rb") as stream:
                end = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, end - 256 * 1024))
                for line in reversed(stream.read().splitlines()):
                    row = decode(line)
                    content = object_or_empty(row.get("message")).get("content")
                    human = isinstance(content, str) or (
                        isinstance(content, list)
                        and any(object_or_empty(item).get("type") in ("text", "image")
                                for item in content)
                        and not any(object_or_empty(item).get("type") == "tool_result"
                                    for item in content)
                    )
                    if (row.get("type") == "user" and not row.get("isSidechain")
                            and not row.get("isMeta") and not row.get("sourceToolAssistantUUID")
                            and row.get("userType") in ("external", None)
                            and human
                            and clean(row.get("uuid"))):
                        return clean(row["uuid"])
        except OSError:
            pass
    return clean(payload.get("last_assistant_message"))


def codex_main(meta):
    # Other sources include exec, guardian, peer agents, and editor/remote clients.
    return (meta.get("source") == "cli" and not meta.get("parent_thread_id")
            and bool(clean(meta.get("id")) or clean(meta.get("session_id"))))


def codex_event(meta, record):
    if not codex_main(meta) or record.get("type") != "event_msg":
        return None
    payload = object_or_empty(record.get("payload"))
    if payload.get("type") not in ("task_complete", "turn_complete"):
        return None
    turn = clean(payload.get("turn_id"))
    if not turn or payload.get("root_turn_id") not in (None, turn):
        return None
    session = clean(meta.get("id")) or clean(meta.get("session_id"))
    cwd = clean(payload.get("cwd")) or clean(meta.get("cwd"))
    error = payload.get("error")
    if error is not None:
        details = object_or_empty(error)
        if details.get("codex_error_info") in ("usage_limit_exceeded", "usageLimitExceeded"):
            event = quota_event("codex", session, cwd, details, clean(details.get("message")))
            return Event("codex", "usage_limit", session, cwd, turn,
                         reset=event.reset, intervention=event.intervention)
    return None


def codex_stop_event(payload):
    """Translate Codex's native Stop hook payload without interpreting its text."""
    if object_or_empty(payload).get("hook_event_name") != "Stop":
        return None
    session = clean(payload.get("session_id"))
    turn = clean(payload.get("turn_id"))
    cwd = clean(payload.get("cwd"))
    if not session or not turn or not cwd:
        return None
    summary = clean(payload.get("last_assistant_message"))
    return Event("codex", "completion", session, cwd, turn, summary)


def decode(raw):
    try:
        return object_or_empty(json.loads(raw))
    except (ValueError, UnicodeError, RecursionError):
        return {}


def project_name(cwd):
    if not cwd:
        return "Unknown project"
    path = Path(cwd)
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if result.returncode == 0:
            path = Path(result.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return path.name or str(path)


def notification(event, config):
    name = NAMES[event.agent]
    label = {
        "completion": "Assignment completed",
        "usage_limit": "Usage limit reached",
        "owner_intervention": "Owner action needed",
    }.get(event.category, "Agent update")
    title = f"{name} · {label}"
    fields = [f"Project: {project_name(event.cwd)[:160]}", f"Host: {socket.gethostname()[:120]}"]
    if event.reset:
        fields.append(f"Reset: {event.reset}")
    if event.intervention:
        fields.append(event.intervention)
    if event.summary and enabled(config, event.agent, "include_summary"):
        summary = event.summary
        for secret in object_or_empty(config.get("pushover")).values():
            if isinstance(secret, str) and secret:
                summary = summary.replace(secret, "[redacted]")
        fields.extend(("", summary))
    return title, "\n".join(fields)[:1024]


class DeliveryRejected(ValueError):
    pass


class DeliveryConnectionFailed(OSError):
    """Connection setup failed before the notification POST was written."""


def delivery_connection_failed(error):
    return (isinstance(error, DeliveryConnectionFailed)
            or isinstance(error, URLError)
            and isinstance(error.reason, DeliveryConnectionFailed))


def provider_rejected(error):
    return (isinstance(error, DeliveryRejected)
            or isinstance(error, HTTPError) and 400 <= error.code < 500)


class CooperativeConnection(HTTPSConnection):
    def connect(self):
        try:
            super().connect()
        except OSError as error:
            raise DeliveryConnectionFailed(error.errno, "HTTPS connection setup failed") from error


class CooperativeHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(CooperativeConnection, request, context=self._context)


class NoDeliveryRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        # Keep delivery on the configured provider endpoint. A failed reconnect
        # after a redirect would otherwise obscure an earlier transmission.
        return None


def push(config, title, message, *, cooperative=False):
    credentials = config["pushover"]
    data = urlencode(dict(token=credentials["token"], user=credentials["user"],
                          title=title, message=message)).encode()
    request = Request("https://api.pushover.net/1/messages.json", data=data, method="POST")
    open_request = (build_opener(CooperativeHTTPSHandler(), NoDeliveryRedirect()).open
                    if cooperative else urlopen)
    with open_request(request, timeout=5) as response:
        if json.load(response).get("status") != 1:
            raise DeliveryRejected("Pushover rejected the message")


def quota_window(reset, now):
    if not reset:
        return "", 1800
    try:
        try:
            instant = dt.datetime.fromisoformat(reset)
        except ValueError:
            wall_time, _, zone = reset.partition(" (")
            timezone = ZoneInfo(zone.rstrip(")")) if zone else None
            current = dt.datetime.fromtimestamp(now, timezone)
            wall_time = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", wall_time)
            wall_time = re.sub(r"\s*(am|pm)$", r" \1", wall_time, flags=re.I)
            for date_format in ("%b %d, %Y ", "%B %d, %Y ", "%b %d ", "%B %d ", ""):
                for time_format in ("%I:%M %p", "%H:%M"):
                    try:
                        value = dt.datetime.strptime(wall_time, date_format + time_format)
                    except ValueError:
                        continue
                    if not date_format:
                        value = dt.datetime.combine(current.date(), value.time())
                    elif "%Y" not in date_format:
                        value = value.replace(year=current.year)
                    instant = value.replace(tzinfo=timezone)
                    if not date_format and instant.timestamp() < now - 120:
                        instant += dt.timedelta(days=1)
                    break
                else:
                    continue
                break
            else:
                raise ValueError("unknown reset format")
        deadline = instant.timestamp()
        ttl = max(120, min(DAYS_30, deadline - now + 120))
        return str(int(deadline // 60)), ttl
    except (ValueError, OverflowError, OSError, ZoneInfoNotFoundError):
        return re.sub(r"\s+", "", reset.lower()), 1800


def reserve(event, now=None):
    now = time.time() if now is None else now
    root = state_path()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Retain a digest only. The transaction commits before network I/O.
    parts = [event.agent, event.category, event.session]
    if event.category == "completion":
        parts.append(event.identity)
        ttl = DAYS_30
    elif event.category == "owner_intervention":
        parts.append(event.identity)
        ttl = DAYS_30 if event.identity.startswith("prompt:") else 1800
    else:
        window, ttl = quota_window(event.reset, now)
        parts.append(window)
    digest = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    with sqlite3.connect(root / "events.sqlite", timeout=5) as database:
        database.execute("CREATE TABLE IF NOT EXISTS sent (id TEXT PRIMARY KEY, expires REAL)")
        database.execute("DELETE FROM sent WHERE expires <= ?", (now,))
        return bool(database.execute("INSERT OR IGNORE INTO sent VALUES (?, ?)",
                                     (digest, now + ttl)).rowcount)


def release_reservation(event):
    if event.category != "owner_intervention":
        return
    digest = hashlib.sha256(json.dumps(
        [event.agent, event.category, event.session, event.identity]
    ).encode()).hexdigest()
    root = state_path()
    with sqlite3.connect(root / "events.sqlite", timeout=5) as database:
        database.execute("DELETE FROM sent WHERE id = ?", (digest,))


def record_owner_failure(event, classification, attempts):
    classifications = {
        "configuration_error",
        "connection_failed",
        "connection_exhausted",
        "provider_rejected",
        "unknown_outcome",
    }
    if event.category != "owner_intervention" or classification not in classifications:
        return
    record = {
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "category": "owner_intervention",
        "source": "interactive" if event.retry_async else "terminal",
        "failure": classification,
        "attempts": attempts,
    }
    encoded = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    root = state_path()
    path = root / OWNER_FAILURES_FILE
    lock_path = root / f"{OWNER_FAILURES_FILE}.lock"
    temporary = None
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise OSError("private diagnostic directory unavailable")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.chmod(root, 0o700)

        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock_fd, "r+b") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise OSError("private diagnostic lock unavailable")
            os.fchmod(lock.fileno(), 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                except FileNotFoundError:
                    existing = b""
                else:
                    with os.fdopen(fd, "rb") as current:
                        info = os.fstat(current.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                            raise OSError("private diagnostic file unavailable")
                        os.fchmod(current.fileno(), 0o600)
                        if info.st_size > MAX_OWNER_FAILURE_BYTES:
                            current.seek(info.st_size - MAX_OWNER_FAILURE_BYTES)
                            current.readline()
                        existing = current.read(MAX_OWNER_FAILURE_BYTES + 1)

                lines = [line for line in existing.splitlines(keepends=True)
                         if line.endswith(b"\n")]
                lines.append(encoded)
                while (len(lines) > MAX_OWNER_FAILURE_LINES
                       or sum(map(len, lines)) > MAX_OWNER_FAILURE_BYTES):
                    lines.pop(0)
                contents = b"".join(lines)
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=root, delete=False
                ) as output:
                    temporary = Path(output.name)
                    os.fchmod(output.fileno(), 0o600)
                    output.write(contents)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, path)
                temporary = None
                directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except (OSError, ValueError, TypeError):
        try:
            print("agent-notify: could not write private owner-intervention diagnostic",
                  file=sys.stderr)
        except OSError:
            pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def finish_owner_failure(event, classification, attempts, *, release):
    if release:
        try:
            release_reservation(event)
        finally:
            record_owner_failure(event, classification, attempts)
    else:
        record_owner_failure(event, classification, attempts)


def dispatch_owner_intervention(event, config, title, message):
    if not reserve(event):
        return
    retry = event.retry_async
    maximum_attempts = len(OWNER_RETRY_DELAYS) + 1 if retry else 1
    deadline = time.monotonic() + OWNER_RETRY_BUDGET if retry else None
    last_connection_error = None
    for attempt in range(1, maximum_attempts + 1):
        if retry and attempt > 1 and time.monotonic() >= deadline:
            finish_owner_failure(
                event, "connection_exhausted", attempt - 1, release=True,
            )
            raise last_connection_error
        try:
            push(config, title, message, cooperative=True)
            return
        except (OSError, ValueError, URLError) as error:
            if delivery_connection_failed(error):
                if retry and attempt < maximum_attempts:
                    delay = OWNER_RETRY_DELAYS[attempt - 1]
                    if time.monotonic() + delay < deadline:
                        last_connection_error = error
                        time.sleep(delay)
                        continue
                classification = "connection_exhausted" if retry else "connection_failed"
                finish_owner_failure(event, classification, attempt, release=True)
            elif provider_rejected(error):
                finish_owner_failure(event, "provider_rejected", attempt, release=True)
            else:
                finish_owner_failure(event, "unknown_outcome", attempt, release=False)
            raise


def dispatch(event, path):
    if event is None:
        return
    config = load_config(path, require_credentials=False)
    if not enabled(config, event.agent, event.category):
        return
    try:
        config = load_config(path)
    except (OSError, ValueError):
        if event.category == "owner_intervention":
            record_owner_failure(event, "configuration_error", 0)
        raise
    title, message = notification(event, config)
    if event.category == "owner_intervention":
        dispatch_owner_intervention(event, config, title, message)
    elif reserve(event):
        push(config, title, message)


def event_timestamp(record):
    try:
        stamp = dt.datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo else 0
    except (KeyError, ValueError, AttributeError, OverflowError):
        return 0


class Rollouts:
    """Read complete appended JSONL records with independent in-memory file cursors."""

    def __init__(self, root, since, deliver, observe=None):
        self.root, self.since, self.deliver = root, since, deliver
        self.cursors = {}
        self.observe = observe

    def poll(self):
        for path in self.root.rglob("rollout-*.jsonl"):
            try:
                self.read(path)
            except (FileNotFoundError, PermissionError):
                continue

    def read(self, path):
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_mtime < self.since:
                return
            identity = info.st_dev, info.st_ino
            old_id, offset, meta, skipping = self.cursors.get(path, (None, 0, {}, False))
            if old_id != identity or info.st_size < offset:
                offset, meta, skipping = 0, {}, False
            stream.seek(offset)
            while stream.tell() < info.st_size:
                start = stream.tell()
                raw = stream.readline(MAX_RECORD + 1)
                if not raw.endswith(b"\n"):
                    if len(raw) <= MAX_RECORD and not skipping:
                        stream.seek(start)
                        break
                    skipping = True
                    continue
                if skipping or len(raw) > MAX_RECORD:
                    skipping = False
                    continue
                record = decode(raw)
                if record.get("type") == "session_meta":
                    meta = object_or_empty(record.get("payload"))
                    if not codex_main(meta) and not (self.observe is not None and codex_usage_main(meta)):
                        stream.seek(info.st_size)
                        break
                elif event_timestamp(record) >= self.since:
                    if self.observe is not None:
                        self.observe.extend(codex_usage(meta, record))
                    self.deliver(codex_event(meta, record))
            self.cursors[path] = identity, stream.tell(), meta, skipping


def guarded_dispatch(event, path):
    if event is not None and event.category == "usage_limit":
        collect_usage(path, event=event)
    try:
        dispatch(event, path)
    except (OSError, ValueError, sqlite3.Error, URLError) as error:
        if event is not None and event.category == "owner_intervention":
            if delivery_connection_failed(error):
                result = "connection failed before sending"
            elif provider_rejected(error):
                result = "Pushover rejected the message"
            else:
                result = "provider outcome is unknown"
            print(f"agent-notify: Claude owner-intervention delivery failed ({result}); "
                  "run agent-notify doctor", file=sys.stderr)
        else:
            print("agent-notify: delivery failed; run agent-notify doctor", file=sys.stderr)


def watch(codex_home, path):
    # A short replay window covers routine service restarts. Install time prevents
    # initial replay, and the shared database absorbs duplicates after a restart.
    installed = state_path() / "codex-installed"
    floor = float(installed.read_text()) if installed.is_file() else time.time()
    observations = []
    watcher = Rollouts(codex_home / "sessions", max(floor, time.time() - 300),
                       lambda event: guarded_dispatch(event, path), observations)
    active = ActiveAllowance(path, codex_home)
    while True:
        watcher.poll()
        settings = active_settings(path)
        if not settings.get("passive", True):
            observations.clear()
        observations.extend(active.poll(settings))
        observations.sort(key=lambda obs: obs.observed_at)
        collect_usage(path, observations, wake=True)
        observations.clear()
        time.sleep(2)


def claude_cli_process():
    # The entrypoint is set by Claude, including for SDK sessions.
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "cli") != "cli":
        return False
    # Identify a Claude binary invoked with print mode. Descendants of an
    # interactive top-level client still share its entrypoint and hook payload.
    pid = os.getppid()
    ancestors = 0
    while pid > 1:
        try:
            proc = Path("/proc") / str(pid)
            args = (proc / "cmdline").read_bytes().split(b"\0")
            command = (proc / "comm").read_text().strip()
            if command == "claude" or Path(os.fsdecode(args[0])).name == "claude":
                if b"-p" in args or b"--print" in args:
                    return False
                ancestors += 1
            pid = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return ancestors < 2


def hook(path):
    raw = sys.stdin.buffer.read(MAX_RECORD + 1)
    payload = decode(raw) if len(raw) <= MAX_RECORD else {}
    if not claude_main(payload) or not claude_cli_process():
        return
    if payload.get("hook_event_name") == "UserPromptSubmit":
        config = load_config(path, require_credentials=False)
        if enabled(config, "claude", "completion"):
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit", "additionalContext": INSTRUCTION,
            }}))
    else:
        guarded_dispatch(claude_event(payload), path)


def codex_stop(path):
    try:
        raw = sys.stdin.buffer.read(MAX_RECORD + 1)
        if len(raw) > MAX_RECORD or codex_stop_event(decode(raw)) is None:
            return
        command = [sys.executable, str(Path(__file__).resolve()), "--config",
                   str(path.resolve()), "resolve-codex-stop"]
        # No inherited hook pipes. Codex can finish the turn as soon as we exit.
        # TemporaryFile is private and unlinked, and avoids blocking on a child pipe.
        with tempfile.TemporaryFile() as payload:
            payload.write(raw)
            payload.seek(0)
            subprocess.Popen(command, stdin=payload, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except (OSError, ValueError):
        print("agent-notify: could not launch Codex Stop resolver", file=sys.stderr)


def codex_terminal_record(path, session, turn, timeout):
    """Wait for a complete JSONL terminal row after the synchronous Stop returns."""
    deadline = time.monotonic() + timeout
    scanned = None
    while True:
        try:
            with path.open("rb") as stream:
                info = os.fstat(stream.fileno())
                version = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
                if version != scanned:
                    scanned = version
                    meta = decode(stream.readline(MAX_RECORD + 1))
                    if meta.get("type") == "session_meta":
                        fields = object_or_empty(meta.get("payload"))
                        if (clean(fields.get("id")) or clean(fields.get("session_id"))) != session:
                            return None
                        stream.seek(max(0, info.st_size - 2 * MAX_RECORD))
                        if stream.tell():
                            stream.readline(MAX_RECORD + 1)
                        rows = stream.read(2 * MAX_RECORD).splitlines(keepends=True)
                        for raw in reversed(rows):
                            if not raw.endswith(b"\n") or len(raw) > MAX_RECORD:
                                continue
                            record = decode(raw)
                            payload = object_or_empty(record.get("payload"))
                            if (record.get("type") == "event_msg"
                                    and payload.get("type") in (
                                        "task_complete", "turn_complete", "turn_aborted")
                                    and clean(payload.get("turn_id")) == turn
                                    and payload.get("root_turn_id") in (None, turn)):
                                return record
        except OSError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(0.2, remaining))


def resolve_codex_stop(payload, timeout=120.0):
    event = codex_stop_event(payload)
    if event is None:
        return None
    transcript = clean(payload.get("transcript_path"))
    if not transcript:
        # Codex can run Stop without a local history backend. In that case
        # there is no rollout for the quota watcher to correlate.
        return event
    record = codex_terminal_record(Path(transcript), event.session, event.identity, timeout)
    if record is None:
        # A continuing Stop hook can run past any timeout. Never send a
        # speculative completion that could precede a later quota failure.
        return None
    terminal = record["payload"]
    if terminal.get("type") == "turn_aborted":
        return None
    if terminal.get("error") is not None:
        meta = {"source": "cli", "id": event.session, "cwd": event.cwd}
        return codex_event(meta, record)
    return event


REQUESTED = "[Requested] "
TITLE_LIMIT = 250 - len(REQUESTED)
MESSAGE_LIMIT = 1024
SCHEDULER = "agent-notify-scheduled.timer"
COOPERATIVE_ACTIONS = ("send", "schedule", "scheduled", "unschedule", "history", "deliver-due")


def cooperative_content(args):
    title = args.title
    message = args.message
    if message is None:
        message = sys.stdin.read(MESSAGE_LIMIT + 3).removesuffix("\n").removesuffix("\r")
    for label, value, limit in (("Title", title, TITLE_LIMIT),
                                ("Message", message, MESSAGE_LIMIT)):
        if not value.strip() or "\x00" in value or len(value) > limit:
            raise ValueError(f"{label} must contain 1–{limit} characters and no NUL")
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise ValueError(f"{label} must be valid UTF-8") from None
    return title, message


def cooperative_due(args, now):
    if args.delay is not None:
        match = re.fullmatch(r"([1-9][0-9]{0,7})([smhd])", args.delay)
        if not match:
            raise ValueError("Use a relative delay such as 30s, 15m, 2h, or 1d")
        due = now + int(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]
    else:
        try:
            due = dt.datetime.fromisoformat(args.at).timestamp() if re.fullmatch(
                r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d)?(?:Z|[+-][01]\d:[0-5]\d)", args.at
            ) else None
        except (ValueError, OverflowError, OSError):
            due = None
        if due is None:
            raise ValueError("Use an ISO 8601 time with a UTC offset or Z")
    if due <= now:
        raise ValueError("Scheduled time must be in the future")
    if due - now > 366 * 86400:
        raise ValueError("Schedule notifications at most 366 days ahead")
    return due


def scheduler_active():
    try:
        return subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", SCHEDULER],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def cooperative_root():
    root = state_path() / "cooperative"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("Cooperative state directory must be owned by you with mode 700")
    return root


@contextmanager
def cooperative_db():
    path = cooperative_root() / "jobs.sqlite"
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise ValueError("Cooperative database must be a private regular file owned by you")
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
                created REAL NOT NULL, due REAL NOT NULL, finished REAL,
                title TEXT, message TEXT, detail TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status, due)")
        yield db


def cooperative_contains_key(config, title, message):
    for field in ("token", "user"):
        key = config["pushover"][field]
        if key in title or key in message:
            return True
    return False


def cooperative_attempt(path, title, message):
    try:
        config = load_config(path, validate_agents=False)
    except (OSError, ValueError, RecursionError):
        return "failed", "Check the private Pushover configuration, key format, and file mode (600)"
    if cooperative_contains_key(config, title, message):
        return "failed", "Remove Pushover credentials from the notification content"
    try:
        push(config, REQUESTED + title, message, cooperative=True)
    except HTTPError as error:
        if 400 <= error.code < 500:
            return "failed", f"Pushover rejected the request (HTTP {error.code}); check keys and account limits"
        return "unknown", f"Pushover returned HTTP {error.code}; check the device before resending"
    except DeliveryRejected:
        return "failed", "Pushover rejected the notification; check credentials and account limits"
    except OSError as error:
        reason = error.reason if isinstance(error, URLError) else error
        if isinstance(reason, DeliveryConnectionFailed):
            if reason.errno in (errno.EPERM, errno.EACCES):
                return "failed", ("Request was not sent: network access was denied. In Codex, "
                                  "use the absolute installed command and check the Agent Notify approval rule")
            return "failed", ("Request was not sent: HTTPS connection setup failed. "
                              "Check DNS, connectivity, proxy or TLS settings")
        return "unknown", "Delivery could not be confirmed; check connectivity and the device before resending"
    except (ValueError, AttributeError):
        return "unknown", "Delivery could not be confirmed; check connectivity and the device before resending"
    return "accepted", "Pushover accepted the notification"


def cooperative_finish(db, job, status, detail):
    with db:
        db.execute("""UPDATE jobs SET status=?, detail=?, finished=?, title=NULL, message=NULL
                      WHERE id=?""", (status, detail, time.time(), job))


def deliver_due(db, path):
    lock_path = cooperative_root() / "worker.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with db:
            db.execute("""UPDATE jobs SET status='unknown', finished=?, title=NULL, message=NULL,
                          detail='Worker interrupted; check the device before resending'
                          WHERE kind='scheduled' AND status='sending'""", (time.time(),))
        for _ in range(20):
            with db:
                row = db.execute("""UPDATE jobs SET status='sending'
                    WHERE id=(SELECT id FROM jobs WHERE status='pending' AND due<=?
                              ORDER BY due, id LIMIT 1)
                    RETURNING id, title, message""", (time.time(),)).fetchone()
            if row is None:
                return
            cooperative_finish(db, row["id"], *cooperative_attempt(path, row["title"], row["message"]))


def cooperative(args):
    action = args.action
    now = time.time()
    if action in ("send", "schedule"):
        title, message = cooperative_content(args)
        due = cooperative_due(args, now) if action == "schedule" else now
        if action == "schedule":
            if args.config.resolve() != config_path().resolve():
                raise ValueError("Scheduling uses the installed default Pushover configuration")
            try:
                scheduler = json.loads((state_path() / "scheduler-installation.json").read_text())
            except (OSError, ValueError):
                scheduler = {}
            if object_or_empty(scheduler).get("config") != str(args.config.resolve()):
                raise ValueError("Install the scheduler for these XDG paths with ./install.sh scheduler-install")
            try:
                config = load_config(args.config, validate_agents=False)
            except (OSError, ValueError, RecursionError):
                raise ValueError("Check the default private Pushover configuration and file mode") from None
            if cooperative_contains_key(config, title, message):
                raise ValueError("Remove Pushover credentials from the notification content")
        job = uuid.uuid4().hex
    with cooperative_db() as db:
        if action == "send":
            with db:
                db.execute("""INSERT INTO jobs(id,kind,status,created,due,detail)
                              VALUES (?, 'immediate', 'unknown', ?, ?, 'Attempt outcome unconfirmed')""",
                           (job, now, now))
            status, detail = cooperative_attempt(args.config, title, message)
            try:
                cooperative_finish(db, job, status, detail)
            except sqlite3.Error:
                print("agent-notify: could not update cooperative history", file=sys.stderr)
            print(f"{detail} ({job})", file=sys.stdout if status == "accepted" else sys.stderr)
            return 0 if status == "accepted" else 1
        if action == "schedule":
            with db:
                db.execute("""INSERT INTO jobs(id,kind,status,created,due,title,message)
                              VALUES (?, 'scheduled', 'pending', ?, ?, ?, ?)""",
                           (job, now, due, title, message))
            print(job)
        elif action == "unschedule":
            if not re.fullmatch(r"[a-f0-9]{32}", args.id):
                raise ValueError("Supply the full job ID from agent-notify scheduled")
            with db:
                changed = db.execute("""UPDATE jobs SET status='cancelled', finished=?,
                    title=NULL, message=NULL WHERE id=? AND status='pending'""",
                                     (now, args.id)).rowcount
            if not changed:
                raise ValueError("Job was not found or has already been claimed or cancelled")
            print(f"Cancelled {args.id}")
        elif action == "deliver-due":
            deliver_due(db, args.config)
        else:
            if action == "scheduled":
                rows = db.execute("""SELECT id, due, title, message FROM jobs
                                     WHERE status='pending' ORDER BY due, id""")
            else:
                rows = db.execute("""SELECT id, kind, status, created, due, finished, detail FROM jobs
                                     WHERE status!='pending' ORDER BY created DESC LIMIT ?""",
                                  (args.limit,))
            result = []
            for row in rows:
                item = dict(row)
                for key in ("created", "due", "finished"):
                    if item.get(key) is not None:
                        item[key] = dt.datetime.fromtimestamp(item[key], dt.timezone.utc).isoformat()
                result.append(item)
            print(json.dumps(result, indent=2))
    return 0


def cooperative_parsers(actions):
    for name, help_text in (("send", "Send an explicitly requested notification"),
                            ("schedule", "Schedule predetermined notification content")):
        command = actions.add_parser(name, help=help_text, description=help_text)
        command.add_argument("--title", required=True, help=f"Title, up to {TITLE_LIMIT} characters")
        command.add_argument("--message", help=f"Body, up to {MESSAGE_LIMIT} characters (default: stdin)")
        if name == "schedule":
            when = command.add_mutually_exclusive_group(required=True)
            when.add_argument("--in", dest="delay", help="Relative time, e.g. 15m or 2h")
            when.add_argument("--at", help="ISO 8601 time including an offset or Z")
    actions.add_parser("scheduled", help="List pending notifications as JSON")
    actions.add_parser("unschedule", help="Cancel a pending notification").add_argument("id")
    actions.add_parser("history", help="List cooperative outcomes as JSON").add_argument(
        "--limit", type=int, choices=range(1, 1001), metavar="1..1000", default=50)
    actions.add_parser("deliver-due", description="Internal entry point for the scheduler service")


# Usage observations and actions are kept separate from automatic delivery's
# existing event identities, cooperative jobs, and Pushover history.
USAGE_AGE = 600
# A fixed slack band around the first reported deadline. Codex emits integer
# seconds and the reproduced disagreement was one second. Five seconds covers
# adjacent quantization and small source skew without tracking a moving target.
RESET_SLACK = 5
USAGE_WINDOWS = {300: "five_hour", 10080: "weekly"}
USAGE_ACTION_LANES = ("command", "pushover")
USAGE_WORKERS = []


def usage_id(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", value) else None


def usage_digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def usage_settings(config):
    """Validate optional settings separately to keep existing features isolated."""
    usage = config.get("usage", {})
    if not isinstance(usage, dict) or usage.keys() - {"rules", "blocking", "commands", "claude_pool", "passive", "active"}:
        raise ValueError("Invalid usage configuration")
    active = usage.get("active", {})
    if (type(usage.get("passive", True)) is not bool or not isinstance(active, dict)
            or active.keys() - {"mode", "interval_seconds", "codex_path"}
            or active.get("mode", "off") not in ("off", "when_rules", "always")
            or type(active.get("interval_seconds", 120)) is not int
            or not 60 <= active.get("interval_seconds", 120) <= 3600
            or ("codex_path" in active and (not isinstance(active["codex_path"], str)
                or not Path(active["codex_path"]).is_absolute() or "\0" in active["codex_path"]))):
        raise ValueError("Invalid passive or active allowance settings")
    commands = usage.get("commands", {})
    if not isinstance(commands, dict):
        raise ValueError("Usage commands must be an object")
    for name, command in commands.items():
        if not usage_id(name) or name == "pushover" or not isinstance(command, dict):
            raise ValueError("Invalid usage command name or definition")
        argv = command.get("argv")
        timeout = command.get("timeout_seconds", 30)
        output_limit = command.get("failure_output_limit", 512)
        if (type(command.get("notify_on_failure", False)) is not bool
                or command.get("failure_output", "none") not in ("none", "stderr", "stdout", "both")
                or type(output_limit) is not int or not 0 <= output_limit <= MESSAGE_LIMIT):
            raise ValueError("Invalid usage command failure notification options")
        keys = {"argv", "timeout_seconds", "notify_on_failure", "failure_output", "failure_output_limit"}
        if (command.keys() - keys or not isinstance(argv, list)
                or not 1 <= len(argv) <= 64
                or any(not isinstance(a, str) or "\0" in a or len(a) > 8192 for a in argv)
                or not Path(argv[0]).is_absolute()
                or type(timeout) is not int or not 1 <= timeout <= 300):
            raise ValueError("Usage command requires an absolute argv and a timeout of 1–300 seconds")
    known = set(commands) | {"pushover"}
    ids = set()
    for section in ("rules", "blocking"):
        rules = usage.get(section, [])
        if not isinstance(rules, list) or len(rules) > 100:
            raise ValueError("Usage rule lists must contain at most 100 rules")
        for rule in rules:
            if not isinstance(rule, dict) or not usage_id(rule.get("id")) or rule["id"] in ids:
                raise ValueError("Usage rules need unique IDs")
            ids.add(rule["id"])
            if rule.get("agent", "any") not in (*AGENTS, "any"):
                raise ValueError("Unknown usage rule agent")
            actions = rule.get("actions")
            allowed = known if section == "rules" else set(commands)
            if (not isinstance(actions, list) or not actions
                    or any(not isinstance(a, str) or a not in allowed for a in actions)
                    or len(set(actions)) != len(actions)):
                raise ValueError("Usage rule actions must name distinct supported actions")
            keys = {"id", "agent", "actions"}
            if section == "rules":
                keys |= {"window", "bucket", "remaining"}
                limits = rule.get("remaining")
                if (not isinstance(limits, list) or not 1 <= len(limits) <= 100
                        or any(type(n) is not int or not 0 <= n <= 100 for n in limits)
                        or len(set(limits)) != len(limits)
                        or rule.get("window", "any") not in ("any", *USAGE_WINDOWS.values())
                        or ("bucket" in rule and not usage_id(rule["bucket"]))):
                    raise ValueError("Invalid remaining thresholds, usage window, or bucket")
            if rule.keys() - keys:
                raise ValueError("Unexpected usage rule fields")
    if "claude_pool" in usage and not usage_id(usage["claude_pool"]):
        raise ValueError("Claude pool must be a short identifier")
    return usage


@dataclass(frozen=True)
class UsageObservation:
    agent: str
    pool: str
    bucket: str | None
    window: str
    duration_minutes: int | None
    used_percent: float | None
    reset_at: int | None
    observed_at: float
    source: str
    verified_pool: bool = True

    def metadata(self):
        result = vars(self).copy()
        del result["verified_pool"]
        result["remaining_percent"] = (None if self.used_percent is None else
                                       round(100 - self.used_percent, 6))
        return result


def usage_observation(agent, pool, bucket, slot, minutes, used, reset, stamp, source,
                      *, verified_pool=True):
    minutes = minutes if type(minutes) is int and 0 < minutes <= 5256000 else None
    window = USAGE_WINDOWS.get(minutes, f"minutes:{minutes}" if minutes else f"unknown:{slot}")
    used = float(used) if type(used) in (int, float) and 0 <= used <= 100 else None
    reset = reset if type(reset) is int and 0 < reset <= 253402300799 else None
    return UsageObservation(agent, pool, usage_id(bucket), window, minutes, used, reset, stamp,
                            source, verified_pool)


def codex_usage_main(meta):
    return (meta.get("source") in ("cli", "exec", "vscode")
            and not meta.get("parent_thread_id"))


def codex_usage(meta, record):
    payload = object_or_empty(record.get("payload"))
    if (not codex_usage_main(meta) or record.get("type") != "event_msg"
            or payload.get("type") != "token_count"):
        return
    rate = object_or_empty(payload.get("rate_limits"))
    account = usage_id(meta.get("creator_account_id"))
    user = usage_id(meta.get("creator_user_id"))
    pool = usage_digest("codex", account, user) if account else "local-unknown"
    stamp = event_timestamp(record)
    for slot in ("primary", "secondary"):
        data = object_or_empty(rate.get(slot))
        if data:
            yield usage_observation("codex", pool, rate.get("limit_id"), slot,
                                    data.get("window_minutes"), data.get("used_percent"),
                                    data.get("resets_at"), stamp, "codex_rollout",
                                    verified_pool=bool(account and user))


def claude_usage(payload, pool, stamp):
    rate = object_or_empty(payload.get("rate_limits"))
    for slot, minutes in (("five_hour", 300), ("seven_day", 10080)):
        data = object_or_empty(rate.get(slot))
        if data:
            yield usage_observation("claude", usage_digest("claude", pool) if pool else "local-unknown",
                                    None, slot, minutes, data.get("used_percentage"),
                                    data.get("resets_at"), stamp, "claude_statusline")


def usage_db_path():
    return state_path() / "usage" / "events.sqlite"


@contextmanager
def usage_db(*, readonly=False):
    path = usage_db_path()
    if not readonly:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = path.parent.lstat()
    if (not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid()
            or stat.S_IMODE(folder.st_mode) != 0o700):
        raise ValueError("Usage state directory must be private and owned by the current user")
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("Usage database must be a private regular file")
    target = path.as_uri() + "?mode=ro" if readonly else path
    with closing(sqlite3.connect(target, uri=readonly, timeout=0.15)) as db:
        db.row_factory = sqlite3.Row
        if not readonly:
            db.execute("PRAGMA secure_delete=ON")
            with db:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS windows (
                        scope TEXT PRIMARY KEY, snapshot TEXT NOT NULL, observed REAL NOT NULL,
                        period INTEGER NOT NULL, reset INTEGER);
                    CREATE TABLE IF NOT EXISTS resets (
                        scope TEXT, reset INTEGER, PRIMARY KEY(scope,reset));
                    CREATE TABLE IF NOT EXISTS active_reads (
                        id INTEGER PRIMARY KEY, profile TEXT NOT NULL, finished REAL NOT NULL, error TEXT);
                    CREATE TABLE IF NOT EXISTS reconciled (
                        scope TEXT PRIMARY KEY, jitter INTEGER NOT NULL DEFAULT 0,
                        dropped INTEGER NOT NULL DEFAULT 0);
                    CREATE TABLE IF NOT EXISTS fired (
                        scope TEXT, period INTEGER, rule TEXT, threshold INTEGER,
                        PRIMARY KEY(scope,period,rule,threshold));
                    CREATE TABLE IF NOT EXISTS blocked (
                        id TEXT PRIMARY KEY, expires REAL NOT NULL);
                    CREATE TABLE IF NOT EXISTS actions (
                        id INTEGER PRIMARY KEY, profile TEXT NOT NULL, version TEXT NOT NULL,
                        name TEXT NOT NULL, lane TEXT NOT NULL, event TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending', queued REAL NOT NULL,
                        started REAL, finished REAL, exit_code INTEGER);
                    CREATE INDEX IF NOT EXISTS action_queue ON actions(profile,lane,status,id);
                """)
        yield db


def usage_profile(path):
    return usage_digest(str(path.resolve()))


def queue_usage_actions(db, path, settings, metadata, selected, now):
    profile = usage_profile(path)
    version = usage_digest(settings)
    for name, matches in selected.items():
        event = {**metadata, "matches": matches}
        db.execute("""INSERT INTO actions(profile,version,name,lane,event,queued)
                      VALUES(?,?,?,?,?,?)""",
                   (profile, version, name, "pushover" if name == "pushover" else "command",
                    json.dumps(event), now))


def usage_matches(rule, agent):
    return rule.get("agent", "any") in ("any", agent)


def note_usage_drop(db, scope):
    db.execute("UPDATE reconciled SET dropped=dropped+1 WHERE scope=?", (scope,))


def migrate_usage_scope(db, scope, last):
    if not db.execute("INSERT OR IGNORE INTO reconciled(scope) VALUES(?)", (scope,)).rowcount:
        return
    if not last or last["reset"] is None:
        return
    # The old schema kept reset seconds without their period numbers. A cluster
    # around the currently stored deadline is evidence of a split. Preserve the
    # union from the corresponding recent period suffix; do not rewrite jobs or
    # replay any action. Exact provenance for older legacy periods is unavailable.
    aliases = db.execute("SELECT COUNT(*) FROM resets WHERE scope=? AND reset BETWEEN ? AND ?",
                         (scope, last["reset"] - RESET_SLACK, last["reset"] + RESET_SLACK)
                         ).fetchone()[0]
    if aliases > 1:
        db.execute("""INSERT OR IGNORE INTO fired
                     SELECT scope,?,rule,threshold FROM fired
                     WHERE scope=? AND period>=? AND period<?""",
                   (last["period"], scope, last["period"] - aliases + 1, last["period"]))


def reconcile_usage_period(db, scope, last, observation):
    period = last["period"] if last else 1
    anchor = last["reset"] if last else None
    reset = observation.reset_at
    if reset is None:
        return period, anchor
    if anchor is not None and abs(reset - anchor) <= RESET_SLACK:
        if reset != anchor:
            db.execute("UPDATE reconciled SET jitter=jitter+1 WHERE scope=?", (scope,))
        return period, anchor
    if db.execute("SELECT 1 FROM resets WHERE scope=? AND reset BETWEEN ? AND ?",
                  (scope, reset - RESET_SLACK, reset + RESET_SLACK)).fetchone():
        return None
    if anchor is not None:
        if observation.observed_at < anchor:
            # Before the known boundary, a substantially different deadline
            # alone is not evidence of a reset. Require a usage drop larger
            # than the App Server's integer rounding uncertainty.
            previous = json.loads(last["snapshot"]).get("used_percent")
            if (previous is None or observation.used_percent is None
                    or previous - observation.used_percent <= 1):
                return None
        period += 1
    db.execute("INSERT INTO resets VALUES(?,?)", (scope, reset))
    return period, reset


def usage_sample_is_regression(last, obs):
    if obs.agent != "codex":
        return False
    previous = json.loads(last["snapshot"])
    used = previous.get("used_percent")
    if used is None:
        return False
    if obs.used_percent is None:
        return True  # Sparse data must not erase a usable measurement.
    if previous["source"] == "codex_app_server" and obs.source == "codex_rollout":
        return obs.used_percent < used - 0.5
    if obs.source == "codex_app_server" and previous["source"] == "codex_rollout":
        return obs.used_percent - 0.5 <= used
    return obs.used_percent < used


def record_usage(db, observations, settings, path, now):
    """Commit snapshot, fired thresholds, and action jobs in one transaction."""
    queued = False
    with db:
        db.execute("BEGIN IMMEDIATE")
        for obs in observations:
            scope = usage_digest(obs.agent, obs.pool, obs.bucket, obs.window)
            last = db.execute("SELECT * FROM windows WHERE scope=?", (scope,)).fetchone()
            migrate_usage_scope(db, scope, last)
            if (not now - USAGE_AGE <= obs.observed_at <= now + 5
                    or (obs.reset_at is not None and obs.reset_at <= max(now, obs.observed_at))
                    or (last and obs.observed_at <= last["observed"])):
                note_usage_drop(db, scope)
                continue
            reconciled = reconcile_usage_period(db, scope, last, obs)
            if reconciled is None:
                note_usage_drop(db, scope)
                continue
            period, canonical_reset = reconciled
            if last and period == last["period"] and usage_sample_is_regression(last, obs):
                if canonical_reset != last["reset"]:
                    db.execute("UPDATE windows SET reset=? WHERE scope=?", (canonical_reset, scope))
                note_usage_drop(db, scope)
                continue
            metadata = obs.metadata()
            db.execute("""INSERT INTO windows VALUES(?,?,?,?,?)
                       ON CONFLICT(scope) DO UPDATE SET snapshot=excluded.snapshot,
                       observed=excluded.observed, period=excluded.period, reset=excluded.reset""",
                       (scope, json.dumps(metadata), obs.observed_at, period, canonical_reset))
            if obs.used_percent is None or obs.window not in USAGE_WINDOWS.values():
                continue
            if (obs.agent == "codex" and active_enabled(settings)
                    and (not obs.verified_pool or obs.bucket is None)):
                continue  # Cannot reconcile this source with the authenticated meter.
            selected = {}
            for rule in settings.get("rules", []):
                if (not usage_matches(rule, obs.agent)
                        or rule.get("window", "any") not in ("any", obs.window)
                        or ("bucket" in rule and rule["bucket"] != obs.bucket)):
                    continue
                crossed = [n for n in sorted(rule["remaining"], reverse=True)
                           if (100 - obs.used_percent
                               + (0.5 if obs.source == "codex_app_server" else 0)) <= n
                           and db.execute(
                               "INSERT OR IGNORE INTO fired VALUES(?,?,?,?)",
                               (scope, period, rule["id"], n)).rowcount]
                if crossed:
                    for name in rule["actions"]:
                        selected.setdefault(name, []).append({"rule": rule["id"], "remaining": crossed})
            if selected:
                queue_usage_actions(db, path, settings, {
                    "schema": 1, "type": "usage_threshold", **metadata, "reset_at": canonical_reset,
                }, selected, now)
                queued = True
    return queued


def record_blocking(db, event, settings, path, now):
    rules = [rule for rule in settings.get("blocking", []) if usage_matches(rule, event.agent)]
    if not rules:
        return False
    window, ttl = quota_window(event.reset, now)
    selected = {}
    with db:
        db.execute("DELETE FROM blocked WHERE expires<=?", (now,))
        for rule in rules:
            key = usage_digest(event.agent, event.session, window, rule["id"])
            if db.execute("INSERT OR IGNORE INTO blocked VALUES(?,?)", (key, now + ttl)).rowcount:
                for name in rule["actions"]:
                    selected.setdefault(name, []).append({"rule": rule["id"]})
        if selected:
            reset = None
            try:
                instant = dt.datetime.fromisoformat(event.reset)
                reset = int(instant.timestamp()) if instant.tzinfo else None
            except (ValueError, OverflowError, OSError):
                pass
            queue_usage_actions(db, path, settings, {
                "schema": 1, "type": "usage_limit", "agent": event.agent, "observed_at": now,
                "reset_at": reset, "source": "terminal_quota",
            }, selected, now)
    return bool(selected)


def collect_usage(path, observations=(), event=None, *, wake=False):
    """A short enqueue only. Failures here cannot change automatic delivery."""
    USAGE_WORKERS[:] = [child for child in USAGE_WORKERS if child.poll() is None]
    observations = list(observations)
    if not observations and event is None and not (wake and usage_db_path().is_file()):
        return
    try:
        config = load_config(path, False, validate_agents=False)
        try:
            settings = usage_settings(config)
        except ValueError:
            settings = {}
        if event is not None and not settings.get("blocking"):
            return
        with usage_db() as db:
            queued = record_usage(db, observations, settings, path, time.time()) if observations else False
            if event is not None:
                queued = record_blocking(db, event, settings, path, time.time()) or queued
            if queued or wake:
                kick_usage_workers(db, path)
    except (OSError, ValueError, sqlite3.Error):
        # Keep Codex watcher, Claude status line and existing notifications independent.
        return


def kick_usage_workers(db, path, lanes=USAGE_ACTION_LANES):
    USAGE_WORKERS[:] = [child for child in USAGE_WORKERS if child.poll() is None]
    profile = usage_profile(path)
    for lane in lanes:
        if db.execute("""SELECT 1 FROM actions WHERE profile=? AND lane=?
                        AND status IN ('pending','running') LIMIT 1""", (profile, lane)).fetchone() is None:
            continue
        lock = usage_db_path().parent / f"{profile}-{lane}.lock"
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "rb"):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            child = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).resolve()), "--config", str(path.resolve()),
                 "run-usage-actions", lane, str(fd)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, pass_fds=(fd,),
            )
            # Long-lived watchers must reap workers that have already exited.
            USAGE_WORKERS.append(child)


@dataclass
class CapturedCommandStream:
    capacity: int
    data: bytearray = field(default_factory=bytearray)
    truncated: bool = False

    def add(self, chunk):
        room = self.capacity - len(self.data)
        self.data.extend(chunk[:room])
        self.truncated |= len(chunk) > room


@dataclass(frozen=True)
class UsageCommandResult:
    status: str
    exit_code: int | None
    duration: float
    output: dict[str, CapturedCommandStream] = field(default_factory=dict)


def failure_streams(command):
    selection = command.get("failure_output", "none")
    if not command.get("notify_on_failure") or not command.get("failure_output_limit", 512):
        return ()
    return ("stdout", "stderr") if selection == "both" else (selection,) if selection != "none" else ()


def kill_command_group(child):
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def service_command_pipes(child, data, captures, deadline):
    """Drain selected streams without retaining unlimited bytes or waiting on stdin."""
    with selectors.DefaultSelector() as monitor:
        os.set_blocking(child.stdin.fileno(), False)
        monitor.register(child.stdin, selectors.EVENT_WRITE, "stdin")
        for stream in captures:
            pipe = getattr(child, stream)
            os.set_blocking(pipe.fileno(), False)
            monitor.register(pipe, selectors.EVENT_READ, stream)
        offset = 0
        while child.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            for key, _ in monitor.select(min(0.1, remaining)):
                pipe, stream = key.fileobj, key.data
                try:
                    if stream == "stdin":
                        try:
                            offset += os.write(pipe.fileno(), data[offset:offset + 4096])
                        except BrokenPipeError:
                            offset = len(data)
                        finished = offset == len(data)
                    else:
                        chunk = os.read(pipe.fileno(), 16384)
                        captures[stream].add(chunk)
                        finished = not chunk
                except BlockingIOError:
                    continue
                if finished:
                    monitor.unregister(pipe)
                    pipe.close()
        return True


def drain_command_tail(captures, child):
    # After killing the group, read any bytes still in the buffers. A process
    # that escaped the group cannot keep this final drain running indefinitely.
    for stream, capture in captures.items():
        pipe = getattr(child, stream)
        if pipe.closed:
            continue
        os.set_blocking(pipe.fileno(), False)
        for _ in range(64):
            try:
                chunk = os.read(pipe.fileno(), 16384)
            except BlockingIOError:
                break
            if not chunk:
                break
            capture.add(chunk)
        else:
            capture.truncated = True


def execute_usage_command(command, metadata):
    started = time.monotonic()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "LANG": "C.UTF-8"}
    # Keep extra bytes for UTF-8 and credential redaction at the output boundary.
    capacity = 4 * command.get("failure_output_limit", 512) + 128
    captures = {stream: CapturedCommandStream(capacity) for stream in failure_streams(command)}
    try:
        child = subprocess.Popen(
            command["argv"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE if "stdout" in captures else subprocess.DEVNULL,
            stderr=subprocess.PIPE if "stderr" in captures else subprocess.DEVNULL,
            cwd="/", env=env, start_new_session=True, bufsize=0,
        )
    except (OSError, ValueError):
        return UsageCommandResult("launch_failed", None, time.monotonic() - started)
    try:
        data = (json.dumps(metadata) + "\n").encode()
        ended = service_command_pipes(child, data, captures,
                                      started + command.get("timeout_seconds", 30))
        code = child.returncode if ended else None
    finally:
        kill_command_group(child)
        child.wait()
        try:
            drain_command_tail(captures, child)
        finally:
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()
    status = ("timeout" if not ended else "completed" if code == 0 else
              "terminated" if code < 0 else "failed")
    return UsageCommandResult(status, code, time.monotonic() - started, captures)


def failure_reason(result):
    if result.status == "failed":
        return f"Exit status {result.exit_code}"
    if result.status == "terminated":
        number = -result.exit_code
        try:
            return f"Terminated by {signal.Signals(number).name} (signal {number})"
        except ValueError:
            return f"Terminated by signal {number}"
    if result.status == "timeout":
        return "Execution timed out"
    return "Could not launch the configured executable"


def failure_alert_message(name, event, result, command, config):
    if not command.get("notify_on_failure") or result.status == "completed":
        return None
    kind = {"usage_threshold": "Usage threshold reached", "usage_limit": "Blocking usage limit"}
    parts = [f"Action: {name}", f"Event: {kind[event['type']]} ({NAMES[event['agent']]})"]
    if event.get("window") and event.get("remaining_percent") is not None:
        parts.append(f"Window: {event['window']} · {event['remaining_percent']:g}% remaining")
    parts += [f"Result: {failure_reason(result)}", f"Duration: {result.duration:.2f}s"]
    message = "\n".join(parts)
    output = []
    truncated = False
    credentials = object_or_empty(config.get("pushover"))
    secrets = [credentials.get(key) for key in ("token", "user")]

    def redact(text):
        for secret in secrets:
            if isinstance(secret, str) and secret:
                text = text.replace(secret, "[redacted]")
        return text

    message = redact(message)
    for stream, capture in result.output.items():
        text = ANSI.sub("", capture.data.decode("utf-8", errors="replace"))
        text = redact("".join(c for c in text if c.isprintable() or c in "\n\t").strip())
        if text:
            output.append((stream, text))
        truncated |= capture.truncated
    if not output and not truncated:
        return message
    marker = "\n[Command output truncated]"
    overhead = sum(len(stream) + 3 for stream, _ in output)  # two newlines and a colon
    budget = min(command.get("failure_output_limit", 512),
                 MESSAGE_LIMIT - len(message) - overhead)
    if truncated or sum(len(text) for _, text in output) > budget:
        truncated = True
        budget = min(budget, MESSAGE_LIMIT - len(message) - overhead - len(marker))
    # Give both streams a share, then use any spare room on the longer stream.
    lengths = [min(len(text), max(0, budget // len(output))) for _, text in output]
    spare = max(0, budget - sum(lengths))
    for index, (stream, text) in enumerate(output):
        extra = min(spare, len(text) - lengths[index])
        spare -= extra
        message += f"\n{stream}:\n{text[:lengths[index] + extra]}"
    return message + (marker if truncated else "")


def finish_usage_action(db, row, status, code, failure):
    """Finalize once and atomically enqueue any independent failure alert."""
    now = time.time()
    with db:
        changed = db.execute("""UPDATE actions SET status=?,finished=?,exit_code=?
                             WHERE id=? AND status='running'""",
                             (status, now, code, row["id"])).rowcount
        if changed and row["lane"] == "pushover":
            clear_failure_text(db, row)
        if changed and failure is not None:
            db.execute("""INSERT INTO actions(profile,version,name,lane,event,queued)
                          VALUES(?,?,?,'pushover',?,?)""",
                       (row["profile"], row["version"], row["name"],
                        json.dumps({"type": "command_failure", "execution_id": row["id"],
                                    "message": failure}), now))
            return True
    return False


def clear_failure_text(db, row):
    event = json.loads(row["event"])
    if event.get("type") == "command_failure" and "message" in event:
        del event["message"]
        db.execute("UPDATE actions SET event=? WHERE id=?", (json.dumps(event), row["id"]))


def run_usage_worker(path, lane, fd):
    def terminate(signum, frame):
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, terminate)
    with os.fdopen(fd, "rb"), usage_db() as db:
        profile = usage_profile(path)
        with db:
            interrupted = db.execute("""UPDATE actions SET status='unknown',finished=?
                             WHERE profile=? AND lane=? AND status='running' RETURNING id,event""",
                                    (time.time(), profile, lane)).fetchall()
            if lane == "pushover":
                for row in interrupted:
                    clear_failure_text(db, row)
        while True:
            with db:
                row = db.execute("""UPDATE actions SET status='running',started=?
                              WHERE id=(SELECT id FROM actions WHERE profile=? AND lane=?
                                      AND status='pending' ORDER BY id LIMIT 1)
                              RETURNING *""", (time.time(), profile, lane)).fetchone()
            if row is None:
                return
            status, code, failure = run_usage_action(path, row)
            if finish_usage_action(db, row, status, code, failure):
                try:
                    kick_usage_workers(db, path, ("pushover",))
                except (OSError, sqlite3.Error):
                    # The alert is durable and the next collection can wake its lane.
                    pass


def run_usage_action(path, row):
    try:
        config = load_config(path, row["lane"] == "pushover", validate_agents=False)
        settings = usage_settings(config)
        if usage_digest(settings) != row["version"]:
            return "config_changed", None, None
        event = json.loads(row["event"])
        if row["lane"] == "command":
            command = settings["commands"][row["name"]]
            result = execute_usage_command(command, event)
            failure = failure_alert_message(row["name"], event, result, command, config)
            return result.status, result.exit_code, failure
        if event["type"] == "command_failure":
            push(config, "Agent Notify · Command failed", event["message"])
            return "accepted", None, None
        name = NAMES[event["agent"]]
        thresholds = sorted({n for match in event["matches"] for n in match["remaining"]}, reverse=True)
        reset = event["reset_at"]
        label = event["window"] + (f" ({event['bucket']})" if event["bucket"] else "")
        message = f"{label}: {event['remaining_percent']:g}% remaining"
        message += f"\nThresholds reached: {', '.join(map(str, thresholds))}%"
        if reset:
            message += "\nReset: " + dt.datetime.fromtimestamp(reset, dt.timezone.utc).isoformat()
        message += f"\nHost: {socket.gethostname()}"
        push(config, f"{name} · Usage threshold reached", message)
        return "accepted", None, None
    except (OSError, ValueError, KeyError, AttributeError):
        return "delivery_unconfirmed" if row["lane"] == "pushover" else "config_invalid", None, None


class AllowanceReadError(Exception):
    """A safe, fixed diagnostic for an App Server query failure."""


class CodexAllowanceRPC:
    def __init__(self, process, deadline):
        self.process = process
        self.deadline = deadline
        self.buffer = bytearray()
        self.next_id = 0

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def request(self, method, params=None):
        self.next_id += 1
        identity = self.next_id
        self.send({"id": identity, "method": method, "params": params or {}})
        with selectors.DefaultSelector() as monitor:
            monitor.register(self.process.stdout, selectors.EVENT_READ)
            while True:
                while (end := self.buffer.find(b"\n")) >= 0:
                    reply = decode(self.buffer[:end])
                    del self.buffer[:end + 1]
                    if reply.get("id") != identity:
                        continue
                    if "error" in reply:
                        error = object_or_empty(reply["error"])
                        message = clean(error.get("message")).lower()
                        if error.get("code") == -32601:
                            raise AllowanceReadError("interface_unavailable")
                        if ("authentication" in message or "unauthorized" in message
                                or re.search(r"\b401\b", message)):
                            raise AllowanceReadError("authentication_required")
                        raise AllowanceReadError("account_query_failed")
                    if not isinstance(reply.get("result"), dict):
                        raise AllowanceReadError("invalid_response")
                    return reply["result"]
                remaining = self.deadline - time.monotonic()
                if remaining <= 0 or not monitor.select(remaining):
                    raise AllowanceReadError("timeout")
                chunk = os.read(self.process.stdout.fileno(), 65536)
                if not chunk:
                    raise AllowanceReadError("subprocess_exited")
                self.buffer.extend(chunk)
                if len(self.buffer) > MAX_RECORD:
                    raise AllowanceReadError("response_too_large")


def codex_app_usage(response, account, user, stamp):
    """Normalize only documented fields; a verified identity is mandatory."""
    if not usage_id(account) or not usage_id(user):
        raise AllowanceReadError("unverified_account")
    pool = usage_digest("codex", account, user)
    entries = object_or_empty(response.get("rateLimitsByLimitId"))
    if not entries:
        single = object_or_empty(response.get("rateLimits"))
        bucket = usage_id(single.get("limitId"))
        entries = {bucket: single} if bucket else {}
    for key, raw in entries.items():
        entry = object_or_empty(raw)
        if not usage_id(key) or entry.get("limitId") not in (None, key):
            continue
        for slot in ("primary", "secondary"):
            data = object_or_empty(entry.get(slot))
            if data:
                value = usage_observation("codex", pool, key, slot,
                                          data.get("windowDurationMins"), data.get("usedPercent"),
                                          data.get("resetsAt"), stamp, "codex_app_server")
                if (type(data.get("usedPercent")) is int and value.used_percent is not None
                        and value.duration_minutes is not None
                        and (data.get("resetsAt") is None or
                             (value.reset_at is not None and value.reset_at > stamp))):
                    yield value


def app_account_identity(reply):
    return (usage_id(object_or_empty(reply.get("workspaceRouting")).get("chatgptAccountId")),
            usage_id(reply.get("userId")))


def read_codex_allowance(codex_home, config):
    executable = config.get("codex_path")
    if not executable:
        executable = shutil.which("codex")
        if not executable:
            for directory in (".local/bin", ".npm-global/bin"):
                candidate = Path.home() / directory / "codex"
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    executable = str(candidate)
                    break
    if not executable:
        raise AllowanceReadError("codex_executable_unavailable")
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            [executable, "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=Path.home(),
            env={**os.environ, "CODEX_HOME": str(codex_home.resolve())}, start_new_session=True,
        )
    except OSError as error:
        raise AllowanceReadError("subprocess_launch_failed") from error
    try:
        rpc = CodexAllowanceRPC(process, started + 12)
        rpc.request("initialize", {"clientInfo": {"name": "agent-notify", "version": "1"},
                                   "capabilities": {"experimentalApi": True}})
        rpc.send({"method": "initialized"})
        before = rpc.request("account/read", {"refreshToken": False})
        if not before.get("account"):
            raise AllowanceReadError("authentication_required")
        # The provider does not expose measurement time. Use request start,
        # not receipt time, so a delayed reply cannot overtake a local sample.
        stamp = time.time()
        response = rpc.request("account/rateLimits/read", {"excludeResetCreditDetails": True})
        after = rpc.request("account/read", {"refreshToken": False})
        account, user = app_account_identity(before)
        if (not account or not user or (account, user) != app_account_identity(after)
                or account != response.get("accountId")):
            raise AllowanceReadError("unverified_account")
        observations = list(codex_app_usage(response, account, user, stamp))
        if not observations:
            raise AllowanceReadError("no_valid_allowance")
        return observations
    except OSError as error:
        raise AllowanceReadError("subprocess_io_failed") from error
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=0.4)
        except subprocess.TimeoutExpired:
            kill_command_group(process)
            process.wait()
        process.stdout.close()


def active_enabled(settings):
    mode = settings.get("active", {}).get("mode", "off")
    return mode == "always" or (mode == "when_rules" and any(
        usage_matches(rule, "codex") for rule in settings.get("rules", [])))


def active_settings(path):
    try:
        return usage_settings(load_config(path, False, validate_agents=False))
    except (OSError, ValueError):
        return {}


class ActiveAllowance:
    def __init__(self, path, codex_home):
        self.path, self.codex_home = path, codex_home
        self.results = queue.SimpleQueue()
        self.running = False
        self.next_due = 0
        self.failures = 0
        self.query_options = {}

    def query(self, config):
        try:
            self.results.put((read_codex_allowance(self.codex_home, config), None))
        except AllowanceReadError as error:
            self.results.put(([], str(error)))
        except (OSError, ValueError):
            self.results.put(([], "subprocess_io_failed"))

    def poll(self, settings):
        enabled = active_enabled(settings)
        config = settings.get("active", {})
        interval = config.get("interval_seconds", 120)
        if self.running:
            try:
                rows, error = self.results.get_nowait()
            except queue.Empty:
                return []
            self.running = False
            self.failures = min(6, self.failures + 1) if error else 0
            delay = max(interval, min(900, interval * 2 ** self.failures))
            self.next_due = time.monotonic() + delay
            try:
                with usage_db() as db, db:
                    profile = usage_profile(self.path)
                    db.execute("INSERT INTO active_reads(profile,finished,error) VALUES(?,?,?)",
                               (profile, time.time(), error))
                    db.execute("""DELETE FROM active_reads WHERE profile=? AND id NOT IN
                                  (SELECT id FROM active_reads WHERE profile=? ORDER BY id DESC LIMIT 30)
                                  AND id != COALESCE((SELECT MAX(id) FROM active_reads
                                      WHERE profile=? AND error IS NULL), -1)""",
                               (profile, profile, profile))
            except (OSError, sqlite3.Error, ValueError):
                pass
            return rows if enabled and config == self.query_options else []
        if enabled and time.monotonic() >= self.next_due:
            self.running = True
            self.query_options = config
            threading.Thread(target=self.query, args=(config,), daemon=True).start()
        return []


def usage_refresh(path, home):
    settings = usage_settings(load_config(path, False, validate_agents=False))
    try:
        rows = read_codex_allowance(home, settings.get("active", {}))
    except AllowanceReadError as error:
        print(f"agent-notify: allowance refresh: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"measurement": "read-only App Server query",
                      "windows": [row.metadata() for row in rows]}, indent=2))
    return 0



def usage_report(path):
    settings = usage_settings(load_config(path, False, validate_agents=False))
    result = {
        "measurement": "cached observations only",
        "passive": settings.get("passive", True),
        "active": {"mode": settings.get("active", {}).get("mode", "off"),
                   "eligible": active_enabled(settings),
                   "interval_seconds": settings.get("active", {}).get("interval_seconds", 120),
                   "last_success": None, "last_attempt": None, "recent_failures": []},
        "sources": {"codex": "local token_count.rate_limits rollouts when available",
                    "claude": "optional status-line callback; unavailable if absent"},
        "rules": settings.get("rules", []), "blocking": settings.get("blocking", []),
        "windows": [], "action_outcomes": [],
    }
    if usage_db_path().is_file():
        now = time.time()
        with usage_db(readonly=True) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "active_reads" in tables:
                profile = usage_profile(path)
                result["active"]["last_success"] = db.execute(
                    "SELECT MAX(finished) FROM active_reads WHERE profile=? AND error IS NULL",
                    (profile,)).fetchone()[0]
                attempt = db.execute(
                    "SELECT finished,error FROM active_reads WHERE profile=? ORDER BY id DESC LIMIT 1",
                    (profile,)).fetchone()
                result["active"]["last_attempt"] = dict(attempt) if attempt else None
                result["active"]["recent_failures"] = [dict(r) for r in db.execute(
                    """SELECT finished,error FROM active_reads WHERE profile=? AND error IS NOT NULL
                       ORDER BY id DESC LIMIT 8""", (profile,))]
            for row in db.execute("SELECT * FROM windows ORDER BY observed DESC LIMIT 100"):
                window = json.loads(row["snapshot"])
                window["period"] = row["period"]
                window["canonical_reset_at"] = row["reset"]
                if "reconciled" in tables:
                    counts = db.execute("SELECT jitter,dropped FROM reconciled WHERE scope=?",
                                        (row["scope"],)).fetchone()
                    if counts:
                        window["reconciliation"] = dict(counts)
                window["age_seconds"] = max(0, round(now - row["observed"]))
                window["stale"] = window["age_seconds"] > USAGE_AGE or bool(
                    row["reset"] and row["reset"] <= now)
                window["triggered"] = [dict(x) for x in db.execute(
                    "SELECT rule,threshold FROM fired WHERE scope=? AND period=? ORDER BY rule,threshold DESC",
                    (row["scope"], row["period"]))]
                result["windows"].append(window)
            result["action_outcomes"] = [dict(x) for x in db.execute(
                """SELECT id,name,lane,status,queued,started,finished,exit_code
                   FROM actions WHERE profile=? ORDER BY id DESC LIMIT 50""", (usage_profile(path),))]
    available = {row["agent"] for row in result["windows"] if row["used_percent"] is not None}
    result["source_status"] = {agent: ("cached" if agent in available else "no usable observations")
                               for agent in AGENTS}
    print(json.dumps(result, indent=2))
    return 0


def usage_statusline(path):
    raw = sys.stdin.buffer.read(MAX_RECORD + 1)
    payload = decode(raw) if len(raw) <= MAX_RECORD else {}
    try:
        settings = usage_settings(load_config(path, False, validate_agents=False))
        observations = list(claude_usage(payload, settings.get("claude_pool"), time.time()))
        collect_usage(path, observations, wake=True)
        parts = [f"{obs.window}: {100 - obs.used_percent:g}% left"
                 for obs in observations if obs.used_percent is not None]
        if parts:
            print(" · ".join(parts))
    except (OSError, ValueError):
        return


def doctor(path):
    load_config(path)
    print("Pushover configuration: private, valid key format")
    if (state_path() / "scheduler-installation.json").is_file():
        print("Cooperative scheduler:", "active" if scheduler_active() else "inactive")
    else:
        print("Cooperative scheduler: not installed")
    metadata = state_path() / "installation.json"
    if not metadata.is_file():
        print("Integration: no installation record")
        return 1
    installed = json.loads(metadata.read_text())
    healthy = True
    for agent in installed["agents"]:
        settings = Path(installed[agent])
        if agent == "claude":
            doc = json.loads(settings.read_text())
            hooks = doc.get("hooks", {})
            ok = not doc.get("disableAllHooks") and all(
                any(
                    item.get("command") == installed["claude_command"]
                    and item.get("type") == "command"
                    and item.get("async", False) is async_hook
                    and item.get("timeout") == timeout
                    and group.get("matcher") == matcher
                    for group in hooks.get(event, [])
                    for item in group.get("hooks", [])
                )
                for event, configurations in CLAUDE_HOOKS.items()
                for matcher, async_hook, timeout in configurations
            )
            print("Claude Code hooks:", "registered" if ok else "missing or disabled")
        else:
            home = Path(installed["codex_home"])
            hooks = home / "hooks.json"
            command = installed.get("codex_command")
            hook_ok = False
            if command and hooks.is_file():
                groups = json.loads(hooks.read_text()).get("hooks", {}).get("Stop", [])
                hook_ok = any(item.get("command") == command for group in groups
                              for item in group.get("hooks", []))
            print("Codex native Stop hook:", "registered (check trust in /hooks)"
                  if hook_ok else "missing")
            print("Codex rollout directory:",
                  "present" if (home / "sessions").is_dir() else "waiting for first session")
            ok = hook_ok
            if installed["systemd"]:
                status = subprocess.run(
                    ["systemctl", "--user", "is-active", "--quiet", "agent-notify-codex.service"],
                    check=False,
                )
                print("Codex quota watcher:", "active" if status.returncode == 0 else "inactive")
                ok = ok and status.returncode == 0
            else:
                print("Codex quota watcher: manual mode; check the foreground process")
    for agent in set(AGENTS) - set(installed["agents"]):
        print(f"{NAMES[agent]}: not installed")
    return 0 if healthy else 1


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=config_path())
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("doctor", "test", "hook-claude", "stop-codex", "resolve-codex-stop"):
        actions.add_parser(action)
    actions.add_parser("watch-codex").add_argument(
        "--codex-home", type=Path,
        default=Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")),
    )
    actions.add_parser("usage", help="Inspect cached usage and automatic action outcomes")
    actions.add_parser("usage-refresh", help="Read Codex allowance once without changing state").add_argument(
        "--codex-home", type=Path,
        default=Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")),
    )
    actions.add_parser("usage-statusline", help="Accept Claude status-line JSON on stdin")
    runner = actions.add_parser("run-usage-actions", description="Internal automatic action worker")
    runner.add_argument("lane", choices=USAGE_ACTION_LANES)
    runner.add_argument("fd", type=int)
    cooperative_parsers(actions)
    args = parser.parse_args()
    if args.action in COOPERATIVE_ACTIONS:
        try:
            return cooperative(args)
        except (json.JSONDecodeError, UnicodeError):
            print("agent-notify: invalid configuration or UTF-8 input", file=sys.stderr)
        except ValueError as error:
            print(f"agent-notify: {error}", file=sys.stderr)
        except (OSError, sqlite3.Error):
            print("agent-notify: check cooperative state permissions and disk space", file=sys.stderr)
        except KeyboardInterrupt:
            return 130
        return 1
    try:
        if args.action == "hook-claude":
            hook(args.config)
        elif args.action == "stop-codex":
            codex_stop(args.config)
        elif args.action == "resolve-codex-stop":
            raw = sys.stdin.buffer.read(MAX_RECORD + 1)
            payload = decode(raw) if len(raw) <= MAX_RECORD else {}
            guarded_dispatch(resolve_codex_stop(payload), args.config)
        elif args.action == "watch-codex":
            watch(args.codex_home, args.config)
        elif args.action == "usage":
            try:
                return usage_report(args.config)
            except ValueError as error:
                print(f"agent-notify: {error}", file=sys.stderr)
                return 1
        elif args.action == "usage-refresh":
            return usage_refresh(args.config, args.codex_home)
        elif args.action == "usage-statusline":
            usage_statusline(args.config)
        elif args.action == "run-usage-actions":
            run_usage_worker(args.config, args.lane, args.fd)
        elif args.action == "test":
            push(load_config(args.config), "Agent Notify · Test", f"Host: {socket.gethostname()}")
            print("Pushover accepted the test notification.")
        else:
            return doctor(args.config)
    except (OSError, ValueError, sqlite3.Error, URLError):
        print("agent-notify: command failed; verify paths, private configuration, and connectivity",
              file=sys.stderr)
        return 0 if args.action == "hook-claude" else 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
