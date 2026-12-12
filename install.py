"""Install and maintain user-level integrations without rewriting unrelated hooks."""
import argparse
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import tomllib

from agent_notify import (
    AGENTS, CLAUDE_HOOKS, CLAUDE_LEGACY_HOOKS, SCHEDULER, config_path, load_config,
    state_path, xdg,
)

SOURCE = Path(__file__).resolve().parent
UNIT = "agent-notify-codex.service"
START = "<!-- agent-notify:begin -->"
END = "<!-- agent-notify:end -->"
SHIM = b"#!/bin/sh\n# Muted by agent-notify migration.\nexit 0\n"
KEYS = {"NOTIFY_PUSHOVER_APP_TOKEN": "token", "NOTIFY_PUSHOVER_MALACHI_USER_KEY": "user"}


def dump(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def atomic_write(path, contents, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(contents)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def file_mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def read_json(path, fallback=None):
    if not path.exists():
        return {} if fallback is None else fallback
    with path.open(encoding="utf-8") as stream:
        result = json.load(stream)
    if not isinstance(result, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return result


def checksum(data):
    return hashlib.sha256(data).hexdigest()


class Transaction:
    def __init__(self, state):
        self.root = state / "backups"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory = None
        self.originals = {}
        self.changed = []

    def remember(self, path):
        path = path.resolve()
        if path not in self.originals:
            if self.directory is None:
                self.directory = Path(tempfile.mkdtemp(prefix="snapshot-", dir=self.root))
            key = f"{len(self.originals):02d}-{path.name}"
            if path.is_file():
                (self.directory / key).write_bytes(path.read_bytes())
                entry = {"file": key, "mode": file_mode(path)}
            else:
                entry = {"file": None, "mode": None}
            self.originals[path] = entry
            manifest = {str(target): value for target, value in self.originals.items()}
            atomic_write(self.directory / "manifest.json", dump(manifest), 0o600)
        entry = self.originals[path]
        return str(self.directory / entry["file"]) if entry["file"] else None

    def write(self, path, contents, default_mode=0o600, mode=None):
        target = path.resolve()
        old_mode = file_mode(target) if target.exists() else default_mode
        mode = old_mode if mode is None else mode
        if target.is_file() and target.read_bytes() == contents and old_mode == mode:
            return
        self.remember(target)
        atomic_write(target, contents, mode)
        if target not in self.changed:
            self.changed.append(target)

    def remove(self, path):
        if path.exists():
            self.remember(path)
            target = path.resolve()
            target.unlink()
            if target not in self.changed:
                self.changed.append(target)

    def undo(self):
        for path in reversed(self.changed):
            entry = self.originals[path]
            if entry["file"]:
                atomic_write(path, (self.directory / entry["file"]).read_bytes(), entry["mode"])
            else:
                path.unlink(missing_ok=True)


def claude_command(binary, config):
    command = shlex.join([str(binary), "--config", str(config), "hook-claude"])
    return f"if [ -x {shlex.quote(str(binary))} ]; then exec {command}; fi"


def edit_claude(path, command, add, tx, originally_present=True, had_hooks=True):
    doc = read_json(path)
    before = copy.deepcopy(doc)
    hooks = doc.setdefault("hooks", {})
    for event in (*CLAUDE_HOOKS, *CLAUDE_LEGACY_HOOKS):
        configurations = CLAUDE_HOOKS.get(event, ())
        groups = hooks.get(event, [])
        kept = []
        found = set()
        for group in groups:
            matcher = group.get("matcher")
            expected = next(
                ((expected_async, timeout)
                 for expected_matcher, expected_async, timeout in configurations
                 if expected_matcher == matcher),
                None,
            )
            items = []
            for item in group["hooks"]:
                if item.get("command") != command:
                    items.append(item)
                elif add and expected is not None and matcher not in found:
                    async_hook, timeout = expected
                    normalized = {
                        **item,
                        "type": "command",
                        "command": command,
                        "timeout": timeout,
                    }
                    if async_hook:
                        normalized["async"] = True
                    else:
                        normalized.pop("async", None)
                    items.append(normalized)
                    found.add(matcher)
            if items != group["hooks"]:
                if items:
                    kept.append({**group, "hooks": items})
            else:
                kept.append(group)
        if add:
            for matcher, async_hook, timeout in configurations:
                if matcher in found:
                    continue
                handler = {"type": "command", "command": command, "timeout": timeout}
                if async_hook:
                    handler["async"] = True
                group = {"hooks": [handler]}
                if matcher is not None:
                    group["matcher"] = matcher
                kept.append(group)
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if not hooks and not add and not had_hooks:
        doc.pop("hooks", None)
    if doc != before:
        if not doc and not originally_present:
            tx.remove(path)
        else:
            tx.write(path, dump(doc))


def codex_command(binary, config):
    command = shlex.join([str(binary), "--config", str(config), "stop-codex"])
    return f"if [ -x {shlex.quote(str(binary))} ]; then {command}; fi; exit 0"


def edit_codex(path, command, add, tx, originally_present):
    doc = read_json(path)
    before = copy.deepcopy(doc)
    hooks = doc.setdefault("hooks", {})
    groups = hooks.get("Stop", [])
    found = False
    emptied = set()
    for index, group in enumerate(groups):
        kept = []
        for item in group["hooks"]:
            if item.get("command") != command:
                kept.append(item)
            elif add and not found:
                kept.append(item)
                found = True
        if not kept and group["hooks"]:
            emptied.add(index)
        group["hooks"] = kept
    if add and not found:
        groups.append({"hooks": [{"type": "command", "command": command, "timeout": 10}]})
    # Keep empty interior groups so later hook identities and trust do not shift.
    while len(groups) - 1 in emptied:
        groups.pop()
    if groups:
        hooks["Stop"] = groups
    elif emptied:
        hooks.pop("Stop", None)
    if not hooks and ("hooks" not in before or not originally_present):
        doc.pop("hooks", None)
    if doc != before:
        if not doc and not originally_present:
            tx.remove(path)
        else:
            tx.write(path, dump(doc))


def refuse_symlink(path, follow):
    """Standalone writes never silently follow a link into a file that another tool may own."""
    if path.is_symlink() and not follow:
        raise ValueError(
            f"Instruction file {path} is a symbolic link; Agent Notify will not write through it. "
            "Use --instructions managed when another tool owns that file, or pass "
            "--follow-instruction-symlinks to write the link target intentionally"
        )


def remove_instructions(path, tx, originally_present, follow_symlinks=False):
    if not path.is_file():
        return
    before = path.read_bytes()
    block = re.compile(
        rb"(?m)^" + re.escape(START.encode()) + rb"\r?\n.*?^"
        + re.escape(END.encode()) + rb"\r?(?:\n|$)", re.S
    )
    matches = list(block.finditer(before))
    if before.count(START.encode()) != len(matches) or before.count(END.encode()) != len(matches):
        raise ValueError(f"Malformed agent-notify instruction block in {path}")
    after = block.sub(b"", before)
    if after != before:
        refuse_symlink(path, follow_symlinks)
        if not after and not originally_present:
            tx.remove(path)
        else:
            tx.write(path, after)


COOP_START = b"<!-- agent-notify:cooperative:begin -->"
COOP_END = b"<!-- agent-notify:cooperative:end -->"
# The cooperative instructions have one source: this version-controlled fragment.
# Standalone installations prepend it to the agent instruction file. Managed
# installations leave that file to the host, which must include the fragment unchanged.
FRAGMENT = SOURCE / "instructions" / "cooperative.md"
INSTRUCTION_MODES = ("standalone", "managed")


def load_fragment(path=None):
    """Return the cooperative block; refuse a missing, unreadable or malformed fragment."""
    path = FRAGMENT if path is None else path
    try:
        data = path.read_bytes()
    except OSError:
        raise ValueError(f"Agent Notify instruction fragment is missing or unreadable: {path}") from None
    body = data[len(COOP_START) + 1:-(len(COOP_END) + 1)]
    if (not data.startswith(COOP_START + b"\n") or not data.endswith(COOP_END + b"\n")
            or data.count(COOP_START) != 1 or data.count(COOP_END) != 1
            or b"\r" in data or not body.strip()):
        raise ValueError(f"Agent Notify instruction fragment is malformed: {path}")
    return data


try:
    COOP_BLOCK = load_fragment()
except ValueError:
    COOP_BLOCK = None  # maintain() reports the problem before it changes anything.


def claude_imports(claude, codex):
    try:
        if not claude.is_file():
            return False
        lines = claude.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    # Recognize a simple top-level import. For other import layouts, install
    # equivalent instructions directly rather than infer transitive imports.
    for line in lines:
        if not line.strip():
            continue
        if re.fullmatch(r"@[^\s`]+", line):
            target = Path(line[1:]).expanduser()
            if (claude.parent / target).resolve() == codex.resolve():
                return True
        elif not line.startswith("@"):
            break
    return False


def instruction_files(paths):
    """The files each agent reads: (Codex global or non-empty override, Claude CLAUDE.md)."""
    codex = paths["codex_home"] / "AGENTS.md"
    override = codex.with_name("AGENTS.override.md")
    # Codex falls back to AGENTS.md when the override has no content.
    if override.is_file() and override.read_bytes().strip():
        codex = override
    return codex, paths["claude"].with_name("CLAUDE.md")


def edit_cooperative_instructions(data, desired, paths, tx, follow_symlinks=False):
    codex, claude = instruction_files(paths)
    links = {}
    wanted = set()
    if "codex" in desired:
        wanted.add(codex.resolve())
        links[codex.resolve()] = codex
    if "claude" in desired and ("codex" not in desired or not claude_imports(claude, codex)):
        wanted.add(claude.resolve())
        links[claude.resolve()] = claude
    previous = {Path(path): existed for path, existed in data.get("cooperative_instructions", {}).items()}
    ownership = {}
    block = load_fragment() if wanted else None
    pattern = re.compile(rb"(?m)^" + re.escape(COOP_START) + rb"\n.*?^"
                         + re.escape(COOP_END) + rb"\n", re.S)
    for path in sorted(wanted | previous.keys()):
        before = path.read_bytes() if path.is_file() else b""
        plain, count = pattern.subn(b"", before)
        if before.count(COOP_START) != count or before.count(COOP_END) != count:
            raise ValueError(f"Malformed Agent Notify cooperative block in {path}")
        existed = previous.get(path, path.is_file())
        after = plain
        if path in wanted:
            after = block + plain
            ownership[str(path)] = existed
        if after != before:
            refuse_symlink(links.get(path, path), follow_symlinks)
            if after or existed:
                tx.write(path, after)
            else:
                tx.remove(path)
    if ownership:
        data["cooperative_instructions"] = ownership
    else:
        data.pop("cooperative_instructions", None)


def holds_fragment(path, block):
    try:
        text = path.read_bytes()
    except OSError:
        return False
    return text.count(block) == 1 and text.count(COOP_START) == 1 and text.count(COOP_END) == 1


def check_managed_instructions(desired, paths):
    """Read-only: the host-owned instruction files must already carry the fragment unchanged."""
    block = load_fragment()
    codex, claude = instruction_files(paths)
    missing = []
    if "codex" in desired and not holds_fragment(codex, block):
        missing.append(str(codex))
    if "claude" in desired and not (
        holds_fragment(claude, block) or (claude_imports(claude, codex) and holds_fragment(codex, block))
    ):
        missing.append(str(claude))
    if missing:
        raise ValueError(
            "Managed instructions: the host instruction source must contain the Agent Notify "
            "fragment exactly once and unchanged (see `install.py print-instructions`): "
            + ", ".join(missing)
        )


def remove_codex_legacy(path, wrapper, tx):
    """Remove a standalone legacy Stop group only when other hook IDs stay put."""
    if not path.is_file():
        return
    before = path.read_text()
    parsed = tomllib.loads(before)
    hooks = parsed.get("hooks", {})
    groups = hooks.get("Stop", [])
    if len(groups) != 1 or set(groups[0]) - {"matcher", "hooks"}:
        return
    handlers = groups[0].get("hooks", [])
    if len(handlers) != 1 or handlers[0].get("command") != str(wrapper):
        return

    group = re.compile(r"(?m)^\[\[hooks\.Stop\]\][^\n]*\n"
                       r"(?:(?!^\[).|\n)*"
                       r"^\[\[hooks\.Stop\.hooks\]\][^\n]*\n"
                       r"(?:(?!^\[).|\n)*")
    after, count = group.subn("", before)
    if count != 1:
        return
    # Keep the previous trust entry. It is harmless without its handler and
    # remains available if the original handler is restored during rollback.
    expected = copy.deepcopy(parsed)
    del expected["hooks"]["Stop"]
    if not expected["hooks"]:
        # An absent implicit parent table is semantically equivalent here.
        del expected["hooks"]
    if tomllib.loads(after) == expected:
        tx.write(path, after.encode())


def migration_keys(path):
    result = {}
    if not path.is_file() or path.stat().st_uid != os.getuid() or file_mode(path) & 0o077:
        raise ValueError("legacy credential source must be a private file owned by this user")
    for line in path.read_text().splitlines():
        match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
        if match and match[1] in KEYS:
            values = shlex.split(match[2], comments=True)
            if len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9]{30}", values[0]):
                raise ValueError("legacy Pushover credentials must be literal 30-character keys")
            result[KEYS[match[1]]] = values[0]
    if set(result) != set(KEYS.values()):
        raise ValueError("both Pushover keys must be present in the legacy source")
    return result


def migrate_legacy(data, agents, source, bindir, paths, tx):
    cfg = config_path()
    config = load_config(cfg, False) if cfg.exists() else read_json(SOURCE / "config.example.json")
    existing = config.setdefault("pushover", {})
    if not all(existing.get(key) for key in KEYS.values()):
        for key, value in migration_keys(source).items():
            if not existing.get(key):
                existing[key] = value
        tx.write(cfg, dump(config), mode=0o600)
    load_config(cfg)
    for agent in agents:
        wrapper = bindir / f"{agent}-notify-wrapper.sh"
        script = bindir / f"{agent}-notify.py"
        if not wrapper.is_file() or agent in data["legacy"]:
            continue
        if not script.is_file():
            raise ValueError(f"Cannot identify the legacy wrapper {wrapper}")
        original = wrapper.read_text()
        if str(script) not in original or str(source) not in original or "source " not in original:
            raise ValueError(f"Cannot identify the legacy wrapper {wrapper}")
        settings = paths[agent] if agent == "claude" else paths["codex_home"] / "config.toml"
        settings_backup = tx.remember(settings)
        tx.remember(script)
        backup = tx.remember(wrapper)
        tx.write(wrapper, SHIM, mode=file_mode(wrapper))
        data["legacy"][agent] = {"wrapper": str(wrapper), "backup": backup,
                                 "mode": file_mode(wrapper), "settings": str(settings),
                                 "settings_backup": settings_backup}
        if agent == "codex" and settings_backup:
            remove_codex_legacy(settings, wrapper, tx)
            data["legacy"][agent]["settings_digest"] = checksum(settings.read_bytes())


def restore_legacy(legacy, tx):
    for agent, entry in legacy.items():
        wrapper = Path(entry["wrapper"])
        if not wrapper.is_file() or wrapper.read_bytes() != SHIM:
            raise ValueError(f"Legacy wrapper was edited after migration: {wrapper}")
        if agent == "codex" and entry.get("settings_digest"):
            settings = Path(entry["settings"])
            backup = Path(entry["settings_backup"])
            if backup.read_bytes() != settings.read_bytes():
                if checksum(settings.read_bytes()) != entry["settings_digest"]:
                    raise ValueError(f"Codex settings changed; restore the legacy hook manually from {backup}")
                tx.write(settings, backup.read_bytes())
        tx.write(wrapper, Path(entry["backup"]).read_bytes(), mode=entry["mode"])


def unit_quote(value):
    # ExecStart uses systemd quoting and specifier/environment expansion rules.
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def service_text(binary, config, state, home):
    command = " ".join(unit_quote(value) for value in (
        binary, "--config", config, "watch-codex", "--codex-home", home,
    ))
    env = unit_quote("XDG_STATE_HOME=" + str(state.parent)).replace("$$", "$")
    return (
        "# Managed by agent-notify\n[Unit]\nDescription=Agent Notify Codex quota watcher\n\n"
        f"[Service]\nType=simple\nEnvironment={env}\n"
        f"ExecStart=:{command}\nRestart=on-failure\nRestartSec=3\nUMask=0077\n\n"
        "[Install]\nWantedBy=default.target\n"
    ).encode()


SCHEDULER_SERVICE = "agent-notify-scheduled.service"


def scheduler_units(binary, config, state):
    command = " ".join(unit_quote(value) for value in (
        binary, "--config", config, "deliver-due",
    ))
    return {
        SCHEDULER_SERVICE: (
            "# Managed by agent-notify\n[Unit]\nDescription=Deliver due Agent Notify messages\n"
            "\n[Service]\nType=oneshot\nUMask=0077\nTimeoutStartSec=180\n"
            f"Environment={unit_quote('XDG_STATE_HOME=' + str(state.parent)).replace('$$', '$')}\n"
            f"ExecStart=:{command}\n"
        ).encode(),
        SCHEDULER: (
            "# Managed by agent-notify\n[Unit]\nDescription=Check for due Agent Notify messages\n"
            "\n[Timer]\nOnCalendar=*-*-* *:*:00 UTC\nAccuracySec=1s\nPersistent=true\n"
            "\n[Install]\nWantedBy=timers.target\n"
        ).encode(),
    }


def maintain_scheduler(action, state):
    installing = action == "scheduler-install"
    binary = Path.home() / ".local/bin/agent-notify"
    metadata = state / "scheduler-installation.json"
    original = read_json(metadata)
    if not installing and not original:
        print("Agent Notify scheduler is not installed.")
        return 0
    if installing:
        installation = read_json(state / "installation.json")
        if not binary.is_file() or installation.get("runtime_digest") != checksum(binary.read_bytes()):
            raise ValueError("Install or update the Agent Notify runtime first")
    unit_dir = xdg("XDG_CONFIG_HOME", ".config") / "systemd/user"
    definitions = scheduler_units(binary, config_path().resolve(), state)
    for name in definitions:
        path = unit_dir / name
        if path.exists() and checksum(path.read_bytes()) != original.get(name):
            raise ValueError(f"Scheduler unit was edited or is not managed by Agent Notify: {path}")
    subprocess.run(["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL, check=True)
    tx = Transaction(state)
    try:
        if installing:
            for name, content in definitions.items():
                tx.write(unit_dir / name, content, mode=0o644)
            digests = {name: checksum(content) for name, content in definitions.items()}
            tx.write(metadata, dump({"config": str(config_path().resolve()), **digests}))
            systemctl("daemon-reload")
            systemctl("enable", "--now", SCHEDULER)
            systemctl("is-active", "--quiet", SCHEDULER)
        else:
            systemctl("disable", "--now", SCHEDULER)
            # Let any already claimed request finish before removing the unit.
            for name in definitions:
                tx.remove(unit_dir / name)
            tx.remove(metadata)
            systemctl("daemon-reload")
    except (OSError, ValueError, subprocess.CalledProcessError):
        if installing and not original:
            subprocess.run(["systemctl", "--user", "disable", "--now", SCHEDULER], check=False)
        tx.undo()
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        if original:
            subprocess.run(["systemctl", "--user", "enable", "--now", SCHEDULER], check=False)
        raise
    print("Agent Notify scheduler " + ("enabled." if installing else "removed; queue and history retained."))
    if tx.directory:
        print("Backup snapshot:", tx.directory)
    return 0


def systemctl(*args):
    subprocess.run(["systemctl", "--user", *args], check=True)


def configure(args):
    if args.action == "print-instructions":
        sys.stdout.buffer.write(load_fragment())
        sys.stdout.flush()
        return 0
    state = state_path()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.action in ("scheduler-install", "scheduler-remove"):
            return maintain_scheduler(args.action, state)
        return maintain(args, state)


def maintain(args, state):
    metadata = state / "installation.json"
    data = read_json(metadata, {"agents": [], "legacy": {}, "systemd": False})
    old_systemd = data["systemd"]
    current = set(data["agents"])
    cfg = config_path()
    bindir = Path.home() / ".local/bin"
    binary = bindir / "agent-notify"
    unit = xdg("XDG_CONFIG_HOME", ".config") / "systemd/user" / UNIT
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).resolve()
    claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")).resolve()
    default_instructions = codex_home / "AGENTS.md"
    override = codex_home / "AGENTS.override.md"
    paths = {
        "codex_home": Path(data.get("codex_home", codex_home)),
        "codex": Path(data.get("codex", override if override.is_file() else default_instructions)),
        "claude": Path(data.get("claude", claude_home / "settings.json")),
    }
    command = data.get("claude_command", claude_command(binary, cfg))
    codex_hooks = paths["codex_home"] / "hooks.json"
    stop_command = data.get("codex_command", codex_command(binary, cfg))
    removing = args.action in ("uninstall", "rollback")
    # The instruction mode is persisted, so update, uninstall and rollback keep it
    # unless the operator explicitly passes --instructions again.
    mode = getattr(args, "instructions", None) or data.get("instructions", "standalone")
    if mode not in INSTRUCTION_MODES:
        raise ValueError(f"Unknown instruction mode in {metadata}: {mode}")
    follow_symlinks = bool(getattr(args, "follow_instruction_symlinks", False))
    scheduler_installed = (state / "scheduler-installation.json").is_file()
    if args.action == "update" and not current and not scheduler_installed:
        raise ValueError("No integrations are installed. Run install first.")
    target = set(args.agents or (AGENTS if args.action == "install" else current))
    desired = current - target if removing else current | target
    new_systemd = "codex" in desired and (
        old_systemd if removing or args.no_systemd is None and "codex" in current
        else not args.no_systemd
    )
    if binary.exists() and (
        not data.get("runtime_digest") or checksum(binary.read_bytes()) != data["runtime_digest"]
    ):
        raise ValueError(f"Existing launcher is not the installed agent-notify file: {binary}")
    if unit.exists() and (
        not data.get("unit_digest") or checksum(unit.read_bytes()) != data["unit_digest"]
    ):
        raise ValueError(f"Existing service file is not the installed agent-notify unit: {unit}")
    if mode == "managed" and not removing:
        check_managed_instructions(desired, paths)
    if old_systemd or new_systemd:
        subprocess.run(
            ["systemctl", "--user", "show-environment"],
            stdout=subprocess.DEVNULL, check=True,
        )
    tx = Transaction(state)
    changed_service = False
    try:
        if args.legacy_env:
            migrate_legacy(data, target, args.legacy_env.resolve(), bindir, paths, tx)
        if not removing and not cfg.exists():
            tx.write(cfg, (SOURCE / "config.example.json").read_bytes())
        if not removing:
            runtime = (SOURCE / "agent_notify.py").read_bytes()
            tx.write(binary, runtime, mode=0o700)
            data["runtime_digest"] = checksum(runtime)
        if "claude" in desired | current:
            if "claude" not in current:
                doc = read_json(paths["claude"])
                data["claude_original"] = paths["claude"].exists()
                data["claude_had_hooks"] = "hooks" in doc
            edit_claude(paths["claude"], command, "claude" in desired, tx,
                        data["claude_original"], data["claude_had_hooks"])
        if "codex" in desired | current:
            if "codex" not in current:
                data["codex_original"] = paths["codex"].exists()
                tx.write(state / "codex-installed", str(time.time()).encode())
            if "codex_hooks_original" not in data:
                data["codex_hooks_original"] = codex_hooks.exists()
            if "codex" in desired:
                if not data.get("codex_command"):
                    tx.remember(paths["codex_home"] / "config.toml")
                data["codex_command"] = stop_command
            edit_codex(codex_hooks, stop_command, "codex" in desired, tx,
                       data["codex_hooks_original"])
            if mode == "standalone":
                remove_instructions(paths["codex"], tx, data["codex_original"], follow_symlinks)
            elif paths["codex"].is_file() and START.encode() in paths["codex"].read_bytes():
                print(f"Left the legacy agent-notify block in host-owned {paths['codex']} unchanged.")
            if "codex" not in desired:
                data.pop("codex_command", None)
                data.pop("codex_hooks_original", None)
        if new_systemd:
            service = service_text(binary, cfg, state, paths["codex_home"])
            tx.write(unit, service, mode=0o644)
            data["unit_digest"] = checksum(service)
        elif old_systemd:
            changed_service = True
            systemctl("disable", "--now", UNIT)
            tx.remove(unit)
            data.pop("unit_digest", None)
        if args.action == "rollback":
            restore_legacy(data["legacy"], tx)
            data["legacy"] = {}
        if mode == "standalone":
            edit_cooperative_instructions(data, desired, paths, tx, follow_symlinks)
            data.pop("released_cooperative_instructions", None)
        elif data.get("cooperative_instructions"):
            # Hand ownership to the host without rewriting or removing its files.
            data["released_cooperative_instructions"] = data.pop("cooperative_instructions")
            print("Released cooperative-instruction ownership to the host; no instruction file was changed.")
        data["instructions"] = mode
        if not desired and not scheduler_installed:
            tx.remove(binary)
            data.pop("runtime_digest", None)
        if "codex" not in desired:
            tx.remove(state / "codex-installed")
        data.update({key: str(value) for key, value in paths.items()})
        data.update(agents=sorted(desired), claude_command=command, systemd=new_systemd)
        tx.write(metadata, dump(data))
        if new_systemd:
            changed_service = True
            systemctl("daemon-reload")
            systemctl("enable", "--now", UNIT)
            if old_systemd and (binary in tx.changed or unit in tx.changed):
                systemctl("restart", UNIT)
            systemctl("is-active", "--quiet", UNIT)
        elif old_systemd:
            systemctl("daemon-reload")
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
        if changed_service and new_systemd and not old_systemd:
            subprocess.run(["systemctl", "--user", "disable", "--now", UNIT], check=False)
        tx.undo()
        if changed_service:
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
            if old_systemd:
                subprocess.run(["systemctl", "--user", "enable", "--now", UNIT], check=False)
                subprocess.run(["systemctl", "--user", "restart", UNIT], check=False)
        raise
    print("Installed integrations:", ", ".join(sorted(desired)) or "none")
    print("Instruction mode:", mode)
    print("Private configuration:", cfg)
    if tx.directory:
        print("Backup snapshot:", tx.directory)
    if "codex" in desired:
        print("Review and trust the Agent Notify Stop hook in Codex with /hooks.")
    if "codex" in desired and not new_systemd:
        print(f"Start the Codex watcher with {shlex.join([str(binary), '--config', str(cfg), 'watch-codex', '--codex-home', str(paths['codex_home'])])}")
    return 0


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "update", "uninstall", "rollback",
                                                  "scheduler-install", "scheduler-remove", "print-instructions"),
                        nargs="?", default="install")
    parser.add_argument("--agents", nargs="+", choices=AGENTS)
    service = parser.add_mutually_exclusive_group()
    service.add_argument("--no-systemd", action="store_true", default=None,
                         help="manage the Codex watcher manually")
    service.add_argument("--systemd", dest="no_systemd", action="store_false",
                         help="manage the Codex watcher with the user service")
    parser.add_argument("--legacy-env", type=Path, help="migrate known legacy wrappers and credentials")
    parser.add_argument("--instructions", choices=INSTRUCTION_MODES,
                        help="standalone (default): manage the cooperative block in the agent instruction file; "
                             "managed: never write that file and require the host to include the fragment. "
                             "The choice is remembered.")
    parser.add_argument("--follow-instruction-symlinks", action="store_true",
                        help="in standalone mode, allow writing through a symlinked instruction file")
    args = parser.parse_args()
    if args.action == "rollback" and args.agents:
        parser.error("rollback applies to all integrations")
    if args.legacy_env and args.action != "install":
        parser.error("--legacy-env is only available with install")
    try:
        return configure(args)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        # Parser failures can include source snippets. Do not echo them.
        if isinstance(error, (json.JSONDecodeError, tomllib.TOMLDecodeError)):
            print("agent-notify: invalid agent settings or private configuration", file=sys.stderr)
        elif isinstance(error, subprocess.CalledProcessError):
            print("agent-notify: user service command failed; check systemctl --user", file=sys.stderr)
        elif isinstance(error, ValueError):
            print(f"agent-notify: {error}", file=sys.stderr)
        else:
            print("agent-notify: could not update local integration files", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
