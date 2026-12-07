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
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

AGENTS = ("codex", "claude")
NAMES = {"codex": "Codex", "claude": "Claude Code"}
CATEGORIES = ("completion", "usage_limit")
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
    for settings_by_agent in settings.values():
        if (not isinstance(settings_by_agent, dict)
                or settings_by_agent.keys() - {*CATEGORIES, "include_summary"}
                or any(type(value) is not bool for value in settings_by_agent.values())):
            raise ValueError("agent category and summary settings must be booleans")
    return data


def enabled(config, agent, setting):
    return config.get("agents", {}).get(agent, {}).get(setting, True)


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
    label = "Assignment completed" if event.category == "completion" else "Usage limit reached"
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
    else:
        window, ttl = quota_window(event.reset, now)
        parts.append(window)
    digest = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    with sqlite3.connect(root / "events.sqlite", timeout=5) as database:
        database.execute("CREATE TABLE IF NOT EXISTS sent (id TEXT PRIMARY KEY, expires REAL)")
        database.execute("DELETE FROM sent WHERE expires <= ?", (now,))
        return bool(database.execute("INSERT OR IGNORE INTO sent VALUES (?, ?)",
                                     (digest, now + ttl)).rowcount)


def dispatch(event, path):
    if event is None:
        return
    config = load_config(path, require_credentials=False)
    if not enabled(config, event.agent, event.category):
        return
    config = load_config(path)
    if reserve(event):
        push(config, *notification(event, config))


def event_timestamp(record):
    try:
        stamp = dt.datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo else 0
    except (KeyError, ValueError, AttributeError, OverflowError):
        return 0


class Rollouts:
    """Read complete appended JSONL records with independent in-memory file cursors."""

    def __init__(self, root, since, deliver):
        self.root, self.since, self.deliver = root, since, deliver
        self.cursors = {}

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
                    if not codex_main(meta):
                        stream.seek(info.st_size)
                        break
                elif event_timestamp(record) >= self.since:
                    self.deliver(codex_event(meta, record))
            self.cursors[path] = identity, stream.tell(), meta, skipping


def guarded_dispatch(event, path):
    try:
        dispatch(event, path)
    except (OSError, ValueError, sqlite3.Error, URLError):
        print("agent-notify: delivery failed; run agent-notify doctor", file=sys.stderr)


def watch(codex_home, path):
    # A short replay window covers routine service restarts. Install time prevents
    # initial replay, and the shared database absorbs duplicates after a restart.
    installed = state_path() / "codex-installed"
    floor = float(installed.read_text()) if installed.is_file() else time.time()
    watcher = Rollouts(codex_home / "sessions", max(floor, time.time() - 300),
                       lambda event: guarded_dispatch(event, path))
    while True:
        watcher.poll()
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
            ok = not doc.get("disableAllHooks") and all(any(item.get("command") == installed["claude_command"]
                         for group in hooks.get(event, []) for item in group.get("hooks", []))
                     for event in ("UserPromptSubmit", "Stop", "StopFailure"))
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
