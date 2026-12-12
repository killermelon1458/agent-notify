import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import agent_notify as notify
import install


class InstallerTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.home = self.root / "home with spaces"
        self.home.mkdir()
        self.bindir = self.home / ".local/bin"
        self.bindir.mkdir(parents=True)
        self.codex = self.root / "codex home"
        self.claude = self.root / "claude home"
        self.codex.mkdir()
        self.claude.mkdir()
        stack.enter_context(patch.object(Path, "home", return_value=self.home))
        stack.enter_context(patch.dict(os.environ, {
            "CODEX_HOME": str(self.codex),
            "CLAUDE_CONFIG_DIR": str(self.claude),
            "XDG_CONFIG_HOME": str(self.root / "config home"),
            "XDG_STATE_HOME": str(self.root / "state home"),
        }))
        original_umask = os.umask(0o077)
        self.addCleanup(os.umask, original_umask)
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def run_installer(self, action="install", agents=None, no_systemd=True, legacy_env=None):
        return install.configure(argparse.Namespace(action=action, agents=agents,
                                                     no_systemd=no_systemd, legacy_env=legacy_env))

    def state(self):
        return json.loads((notify.state_path() / "installation.json").read_text())

    def test_install_reinstall_update_uninstall_and_preserve_unrelated_settings(self):
        settings = self.claude / "settings.json"
        bash_hook = {"hooks": [{"type": "command", "command": "/unrelated/tool"}]}
        base = {"permissions": {"deny": ["Read(/private)"]}, "hooks": {"PreToolUse": [bash_hook]}}
        settings.write_text(json.dumps(base))
        instructions = self.codex / "AGENTS.override.md"
        instructions.write_text("Existing agent instructions without trailing newline")
        original = instructions.read_bytes()
        instructions.write_bytes(
            f"{install.START}\n{notify.INSTRUCTION}\n{install.END}\n".encode() + original
        )
        hooks_path = self.codex / "hooks.json"
        existing = {"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": "unrelated"}
        ]}]}}
        hooks_path.write_text(json.dumps(existing))
        codex_config = self.codex / "config.toml"
        codex_config.write_text('model = "existing"\n')
        self.run_installer(agents=["claude"])
        self.assertEqual(self.state()["agents"], ["claude"])
        self.assertFalse((self.codex / "AGENTS.md").exists())
        self.assertEqual(stat.S_IMODE((self.bindir / "agent-notify").stat().st_mode), 0o700)
        config = notify.config_path()
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        initial = settings.read_bytes()
        installed_hooks = json.loads(initial)["hooks"]
        self.assertEqual(installed_hooks["PreToolUse"][0], bash_hook)
        command = self.state()["claude_command"]
        for event, configurations in notify.CLAUDE_HOOKS.items():
            for matcher, async_hook, timeout in configurations:
                self.assertTrue(any(
                    group.get("matcher") == matcher
                    and any(item.get("command") == command
                            and bool(item.get("async", False)) == async_hook
                            and item.get("timeout") == timeout
                            for item in group.get("hooks", []))
                    for group in installed_hooks[event]
                ))
        self.assertFalse(any(
            item.get("command") == command
            for event in notify.CLAUDE_LEGACY_HOOKS
            for group in installed_hooks.get(event, [])
            for item in group.get("hooks", [])
        ))
        self.run_installer(agents=["claude"])
        self.assertEqual(settings.read_bytes(), initial)
        self.run_installer(agents=["codex"])
        self.assertEqual(self.state()["agents"], ["claude", "codex"])
        self.assertEqual(instructions.read_bytes(), install.COOP_BLOCK + original)
        installed_hooks = hooks_path.read_bytes()
        self.assertEqual(json.loads(installed_hooks)["hooks"]["Stop"][0],
                         existing["hooks"]["Stop"][0])
        self.assertIn("stop-codex", self.state()["codex_command"])
        self.run_installer(agents=["codex"])
        self.assertEqual(hooks_path.read_bytes(), installed_hooks)
        self.assertEqual(codex_config.read_text(), 'model = "existing"\n')
        self.assertEqual(self.state()["codex"], str(instructions))
        # Exercise replacing the installed copy from a later checkout.
        release = self.root / "next checkout"
        release.mkdir()
        deployed = self.bindir / "agent-notify"
        (release / "agent_notify.py").write_bytes(deployed.read_bytes() + b"\n# Updated release\n")
        with patch.object(install, "SOURCE", release):
            self.run_installer("update")
        self.assertTrue(deployed.read_bytes().endswith(b"# Updated release\n"))
        user_change = json.loads(settings.read_text())
        user_change["theme"] = "new"
        settings.write_text(json.dumps(user_change))
        self.run_installer("uninstall", agents=["claude"])
        self.assertEqual(json.loads(settings.read_text()), {**base, "theme": "new"})
        self.assertEqual(self.state()["agents"], ["codex"])
        self.run_installer("uninstall")
        self.assertEqual(instructions.read_bytes(), original)
        self.assertEqual(json.loads(hooks_path.read_text()), existing)
        self.assertFalse(deployed.exists())
        self.assertTrue(config.is_file())
        self.run_installer("uninstall")

    def test_doctor_recognizes_claude_owner_intervention_hooks(self):
        self.run_installer(agents=["claude"])
        config_path = notify.config_path()
        config = json.loads(config_path.read_text())
        config["pushover"] = {"token": "A" * 30, "user": "B" * 30}
        config["agents"]["claude"]["owner_intervention"] = False
        config_path.write_text(json.dumps(config))
        config_path.chmod(0o600)
        self.assertEqual(notify.doctor(config_path), 0)
        self.assertIn("Claude Code hooks: registered", self.output.getvalue())

    def test_update_normalizes_only_managed_claude_hook_shapes(self):
        self.run_installer(agents=["claude"])
        settings = self.claude / "settings.json"
        doc = json.loads(settings.read_text())
        command = self.state()["claude_command"]
        groups = doc["hooks"]["Notification"]
        permission = next(group for group in groups
                          if group.get("matcher") == "permission_prompt")
        permission["source"] = "preserve this group metadata"
        permission["matcher"] = ""
        handler = next(item for item in permission["hooks"]
                       if item.get("command") == command)
        handler.pop("async")
        handler["timeout"] = 1
        permission["hooks"].append({"type": "command", "command": "/unrelated/notification"})
        elicitation = next(group for group in groups
                          if group.get("matcher") == "elicitation_dialog")
        elicitation_handler = next(item for item in elicitation["hooks"]
                                   if item.get("command") == command)
        elicitation_handler["async"] = False
        elicitation_handler["timeout"] = 1
        doc["hooks"]["PermissionRequest"] = [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": command},
            {"type": "command", "command": "/unrelated/permission"},
        ]}]
        settings.write_text(json.dumps(doc))

        self.run_installer("update")

        installed = json.loads(settings.read_text())["hooks"]
        normalized = next(
            item
            for group in installed["Notification"]
            if group.get("matcher") == "permission_prompt"
            for item in group["hooks"]
            if item.get("command") == command
        )
        self.assertTrue(normalized["async"])
        self.assertEqual(normalized["timeout"], 75)
        unrelated_group = next(group for group in installed["Notification"]
                               if group.get("matcher") == "")
        self.assertEqual(unrelated_group["source"], "preserve this group metadata")
        self.assertEqual(unrelated_group["hooks"][0]["command"], "/unrelated/notification")
        repaired_elicitation = next(
            item
            for group in installed["Notification"]
            if group.get("matcher") == "elicitation_dialog"
            for item in group["hooks"]
            if item.get("command") == command
        )
        self.assertTrue(repaired_elicitation["async"])
        self.assertEqual(repaired_elicitation["timeout"], 75)
        self.assertEqual(
            installed["PermissionRequest"][0]["hooks"][-1]["command"],
            "/unrelated/permission",
        )
        self.assertFalse(any(
            item.get("command") == command
            for event in notify.CLAUDE_LEGACY_HOOKS
            for group in installed.get(event, [])
            for item in group["hooks"]
        ))
        config_path = notify.config_path()
        config = json.loads(config_path.read_text())
        config["pushover"] = {"token": "A" * 30, "user": "B" * 30}
        config_path.write_text(json.dumps(config))
        config_path.chmod(0o600)
        self.assertEqual(notify.doctor(config_path), 0)
        stable = settings.read_bytes()
        self.run_installer("install", agents=["claude"])
        self.assertEqual(settings.read_bytes(), stable)
        self.run_installer("uninstall", agents=["claude"])
        removed = json.loads(settings.read_text())["hooks"]
        self.assertFalse(any(
            item.get("command") == command
            for event, groups in removed.items()
            for group in groups
            for item in group.get("hooks", [])
        ))
        self.assertIn("/unrelated/notification", json.dumps(removed))
        self.assertIn("/unrelated/permission", json.dumps(removed))

    def test_doctor_rejects_missing_async_notification_shape(self):
        self.run_installer(agents=["claude"])
        settings = self.claude / "settings.json"
        doc = json.loads(settings.read_text())
        handler = next(
            item for group in doc["hooks"]["Notification"]
            if group.get("matcher") == "permission_prompt"
            for item in group["hooks"]
        )
        handler.pop("async")
        settings.write_text(json.dumps(doc))
        config_path = notify.config_path()
        config = json.loads(config_path.read_text())
        config["pushover"] = {"token": "A" * 30, "user": "B" * 30}
        config_path.write_text(json.dumps(config))
        config_path.chmod(0o600)
        self.assertEqual(notify.doctor(config_path), 0)
        self.assertIn("Claude Code hooks: missing or disabled", self.output.getvalue())

    def test_doctor_rejects_wrong_claude_timeout_and_matcher(self):
        self.run_installer(agents=["claude"])
        settings = self.claude / "settings.json"
        doc = json.loads(settings.read_text())
        group = next(group for group in doc["hooks"]["Notification"]
                     if group.get("matcher") == "permission_prompt")
        group["hooks"][0]["timeout"] = 20
        settings.write_text(json.dumps(doc))
        config_path = notify.config_path()
        config = json.loads(config_path.read_text())
        config["pushover"] = {"token": "A" * 30, "user": "B" * 30}
        config_path.write_text(json.dumps(config))
        config_path.chmod(0o600)
        self.assertEqual(notify.doctor(config_path), 0)
        self.assertIn("Claude Code hooks: missing or disabled", self.output.getvalue())

        group["hooks"][0]["timeout"] = 75
        group["matcher"] = ""
        settings.write_text(json.dumps(doc))
        self.assertEqual(notify.doctor(config_path), 0)
        self.assertEqual(
            self.output.getvalue().count("Claude Code hooks: missing or disabled"),
            2,
        )

    def test_cooperative_shared_import_and_independent_removal(self):
        codex = self.codex / "AGENTS.md"
        claude = self.claude / "CLAUDE.md"
        # Use paths without spaces for the unquoted Claude import syntax.
        shared = self.root / "shared"
        shared.mkdir()
        with patch.dict(os.environ, {"CODEX_HOME": str(shared)}):
            codex = shared / "AGENTS.md"
            codex.write_bytes(b"original")
            imported = b"@../shared/AGENTS.md\nClaude guidance\n"
            claude.write_bytes(imported)
            self.run_installer()
            self.assertEqual(codex.read_bytes(), install.COOP_BLOCK + b"original")
            self.assertEqual(claude.read_bytes(), imported)
            self.run_installer("update")
            self.assertEqual(codex.read_bytes().count(install.COOP_START), 1)
            self.run_installer("uninstall", agents=["codex"])
            self.assertEqual(codex.read_bytes(), b"original")
            self.assertEqual(claude.read_bytes(), install.COOP_BLOCK + imported)
            self.run_installer("uninstall")
            self.assertEqual(claude.read_bytes(), imported)

    def test_scheduler_install_and_remove_independently(self):
        self.run_installer(agents=["claude"])
        with patch.object(install.subprocess, "run") as run:
            self.run_installer("scheduler-install")
            self.run_installer("scheduler-install")
            unit_dir = self.root / "config home/systemd/user"
            timer = unit_dir / notify.SCHEDULER
            service = unit_dir / install.SCHEDULER_SERVICE
            self.assertIn("Persistent=true", timer.read_text())
            self.assertIn("WantedBy=timers.target", timer.read_text())
            self.assertIn("deliver-due", service.read_text())
            self.assertIn("XDG_STATE_HOME=", service.read_text())
            self.assertIn("UMask=0077", service.read_text())
            self.run_installer("uninstall")
            self.assertTrue((self.bindir / "agent-notify").is_file())
            self.run_installer("scheduler-remove")
            self.assertFalse(timer.exists())
            self.assertFalse(service.exists())
            self.assertIn(["systemctl", "--user", "disable", "--now", notify.SCHEDULER],
                          [c.args[0] for c in run.call_args_list])
            self.run_installer("uninstall")
            self.assertFalse((self.bindir / "agent-notify").exists())

    def test_existing_json_without_hooks_is_restored(self):
        settings = self.claude / "settings.json"
        settings.write_text('{"theme": "dark"}')
        self.run_installer(agents=["claude"])
        self.run_installer("uninstall")
        self.assertEqual(json.loads(settings.read_text()), {"theme": "dark"})

    def test_migration_and_rollback_back_up_private_files(self):
        legacy_env = self.root / "credentials"
        legacy_env.write_text(
            "export NOTIFY_PUSHOVER_APP_TOKEN='" + "A" * 30 + "'\n"
            "export NOTIFY_PUSHOVER_MALACHI_USER_KEY=" + "B" * 30 + "\n"
            "export UNRELATED_SECRET=never-copy-this-value\n"
        )
        originals = {}
        for agent in notify.AGENTS:
            script = self.bindir / f"{agent}-notify.py"
            script.write_text("# legacy executable\n")
            wrapper = self.bindir / f"{agent}-notify-wrapper.sh"
            wrapper.write_text(f"#!/bin/bash\nsource {legacy_env}\nexec python3 {script}\n")
            wrapper.chmod(0o750)
            originals[wrapper] = wrapper.read_bytes()
        codex_config = self.codex / "config.toml"
        codex_wrapper = self.bindir / "codex-notify-wrapper.sh"
        codex_config.write_text(
            'model = "test"\n\n[[hooks.Stop]]\n[[hooks.Stop.hooks]]\n'
            f'type = "command"\ncommand = "{codex_wrapper}"\n\n'
            '[hooks.state]\n\n[hooks.state.other]\nenabled = true\n'
        )
        initial = codex_config.read_bytes()
        self.run_installer(legacy_env=legacy_env)
        record = self.state()
        for wrapper in originals:
            self.assertEqual(wrapper.read_bytes(), install.SHIM)
        self.assertNotIn("Stop", tomllib.loads(codex_config.read_text())["hooks"])
        self.assertEqual(notify.load_config(notify.config_path())["pushover"]["user"], "B" * 30)
        for entry in record["legacy"].values():
            backup = Path(entry["backup"])
            self.assertEqual(stat.S_IMODE(backup.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            self.assertEqual(backup.read_bytes(), originals[Path(entry["wrapper"])])
        self.assertIn("UNRELATED_SECRET", legacy_env.read_text())
        self.assertNotIn("never-copy-this-value", notify.config_path().read_text())
        self.assertNotIn("A" * 30, self.output.getvalue())
        self.run_installer("rollback")
        self.assertEqual(codex_config.read_bytes(), initial)
        self.assertFalse((self.codex / "hooks.json").exists())
        self.assertFalse((self.claude / "settings.json").exists())
        for wrapper, original in originals.items():
            self.assertEqual(wrapper.read_bytes(), original)
            self.assertEqual(stat.S_IMODE(wrapper.stat().st_mode), 0o750)

    def test_migration_refuses_to_evaluate_shell(self):
        config = self.root / "legacy"
        sentry = self.root / "side-effect"
        config.write_text(
            f"export NOTIFY_PUSHOVER_APP_TOKEN=$(touch {sentry})\n"
            "export NOTIFY_PUSHOVER_MALACHI_USER_KEY=" + "B" * 30
        )
        with self.assertRaisesRegex(ValueError, "literal"):
            install.migration_keys(config)
        self.assertFalse(sentry.exists())

    def test_mixed_codex_hook_configuration_is_preserved(self):
        configuration = self.codex / "config.toml"
        wrapper = self.bindir / "codex-notify-wrapper.sh"
        configuration.write_text(
            '[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\n'
            f'command = "{wrapper}"\n'
            '[[hooks.Stop.hooks]]\ntype = "command"\ncommand = "/unrelated/check"\n'
        )
        before = configuration.read_bytes()
        install.remove_codex_legacy(configuration, wrapper, install.Transaction(notify.state_path()))
        self.assertEqual(configuration.read_bytes(), before)

    def test_service_lifecycle_and_failure_undo_with_mocked_systemctl(self):
        calls = []

        def service(*args, **kwargs):
            calls.append(args[0])
            return subprocess.CompletedProcess(args[0], 0)

        unit = self.root / "config home/systemd/user" / install.UNIT
        with patch.object(install.subprocess, "run", side_effect=service):
            self.run_installer(agents=["codex"], no_systemd=False)
            self.assertIn("watch-codex", unit.read_text())
            self.run_installer("update", no_systemd=None)
            self.run_installer("uninstall")
        self.assertFalse(unit.exists())
        self.assertIn(["systemctl", "--user", "disable", "--now", install.UNIT], calls)

        def reject(*args, **kwargs):
            if "enable" in args[0]:
                raise subprocess.CalledProcessError(1, args[0])
            return subprocess.CompletedProcess(args[0], 0)

        with patch.object(install.subprocess, "run", side_effect=reject):
            with self.assertRaises(subprocess.CalledProcessError):
                self.run_installer(agents=["codex", "claude"], no_systemd=False)
        self.assertFalse(unit.exists())
        self.assertFalse((self.bindir / "agent-notify").exists())
        self.assertFalse((self.claude / "settings.json").exists())
        self.assertFalse((self.codex / "AGENTS.md").exists())
        self.assertEqual(self.state()["agents"], [])


if __name__ == "__main__":
    unittest.main()
