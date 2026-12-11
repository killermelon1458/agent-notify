"""Standalone and managed ownership of the cooperative agent instructions (issue #1)."""
import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import agent_notify as notify
import install

# Digest of the cooperative block shipped before the fragment file existed.
# Existing standalone installations must keep receiving exactly these bytes.
HISTORICAL_DIGEST = "74bc4264a3e08f2629fa257d9c4888287a5aa98213b6993a163a273223377aed"
HOST_TEXT = b"# Host-owned global instructions\n\nRule one.\n\n"
TAIL_TEXT = b"\nRule two.\n"


class InstructionModeTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        (self.home / ".local/bin").mkdir(parents=True)
        self.codex = self.root / "codex"
        self.claude = self.root / "claude"
        self.codex.mkdir()
        self.claude.mkdir()
        stack.enter_context(patch.object(Path, "home", return_value=self.home))
        stack.enter_context(patch.dict(os.environ, {
            "CODEX_HOME": str(self.codex),
            "CLAUDE_CONFIG_DIR": str(self.claude),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "state"),
        }))
        original_umask = os.umask(0o077)
        self.addCleanup(os.umask, original_umask)
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.block = install.load_fragment()
        self.agents_md = self.codex / "AGENTS.md"

    def run_installer(self, action="install", agents=None, instructions=None, follow=False):
        return install.configure(argparse.Namespace(
            action=action, agents=agents, no_systemd=True, legacy_env=None,
            instructions=instructions, follow_instruction_symlinks=follow))

    def state(self):
        return json.loads((notify.state_path() / "installation.json").read_text())

    def host_file(self, path=None, with_fragment=True):
        path = path or self.agents_md
        path.write_bytes(HOST_TEXT + (self.block if with_fragment else b"") + TAIL_TEXT)
        return path.read_bytes()

    def claude_import(self):
        claude_md = self.claude / "CLAUDE.md"
        claude_md.write_text(f"@{self.agents_md}\n")
        return claude_md

    def snapshot(self, *paths):
        return {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode) for p in paths}

    # --- fragment -----------------------------------------------------------------

    def test_fragment_is_the_single_unchanged_source(self):
        self.assertEqual(hashlib.sha256(self.block).hexdigest(), HISTORICAL_DIGEST)
        self.assertEqual(install.COOP_BLOCK, self.block)
        printed = subprocess.run([sys.executable, str(install.SOURCE / "install.py"), "print-instructions"],
                                 capture_output=True, check=True, cwd=install.SOURCE).stdout
        self.assertEqual(printed, self.block)

    def test_missing_or_malformed_fragment_fails_before_changes(self):
        settings = self.claude / "settings.json"
        settings.write_text("{}")
        before = settings.read_bytes()
        for content in (None, b"no markers\n", self.block.replace(b"\n", b"\r\n"),
                        install.COOP_START + b"\n\n" + install.COOP_END + b"\n"):
            bad = self.root / "fragment.md"
            bad.unlink(missing_ok=True)
            if content is not None:
                bad.write_bytes(content)
            with patch.object(install, "FRAGMENT", bad), self.assertRaisesRegex(ValueError, "fragment"):
                self.run_installer(agents=["claude"])
            self.assertEqual(settings.read_bytes(), before)
            self.assertFalse((self.home / ".local/bin/agent-notify").exists())
        with patch.object(install, "FRAGMENT", self.root / "absent.md"), \
                self.assertRaisesRegex(ValueError, "missing"):
            self.run_installer(agents=["codex"], instructions="managed")

    # --- standalone (default) ------------------------------------------------------

    def test_standalone_default_is_persisted_and_unchanged(self):
        self.agents_md.write_bytes(b"Existing\n")
        self.run_installer(agents=["codex"])
        self.assertEqual(self.agents_md.read_bytes(), self.block + b"Existing\n")
        self.assertEqual(self.state()["instructions"], "standalone")
        self.assertIn(str(self.agents_md.resolve()), self.state()["cooperative_instructions"])
        self.run_installer("update")
        self.assertEqual(self.agents_md.read_bytes(), self.block + b"Existing\n")
        self.run_installer("uninstall")
        self.assertEqual(self.agents_md.read_bytes(), b"Existing\n")

    def test_standalone_refuses_to_write_through_symlink_and_undoes(self):
        target = self.root / "tracked" / "GLOBAL.md"
        target.parent.mkdir()
        target.write_bytes(b"Host rules\n")
        self.agents_md.symlink_to(target)
        settings = self.claude / "settings.json"
        settings.write_text('{"theme": "x"}')
        before = settings.read_bytes()
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.run_installer(agents=["claude", "codex"])
        self.assertEqual(target.read_bytes(), b"Host rules\n")
        self.assertTrue(self.agents_md.is_symlink())
        self.assertEqual(settings.read_bytes(), before)  # transaction undone
        # The intentional opt-in keeps the previous behavior (write the link target).
        self.run_installer(agents=["codex"], follow=True)
        self.assertEqual(target.read_bytes(), self.block + b"Host rules\n")
        self.assertTrue(self.agents_md.is_symlink())

    def test_standalone_symlink_without_needed_change_is_not_an_error(self):
        target = self.root / "GLOBAL.md"
        target.write_bytes(self.block + b"Host rules\n")
        self.agents_md.symlink_to(target)
        self.run_installer(agents=["codex"])
        self.assertEqual(target.read_bytes(), self.block + b"Host rules\n")

    def test_standalone_legacy_block_removal_refuses_symlink(self):
        target = self.root / "GLOBAL.md"
        target.write_bytes(f"{install.START}\nold\n{install.END}\nHost\n".encode())
        self.agents_md.symlink_to(target)
        before = target.read_bytes()
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.run_installer(agents=["codex"])
        self.assertEqual(target.read_bytes(), before)

    # --- managed -------------------------------------------------------------------

    def test_managed_never_writes_host_file_and_keeps_integrations(self):
        content = self.host_file()
        claude_md = self.claude_import()
        before = self.snapshot(self.agents_md, claude_md)
        self.run_installer(instructions="managed")
        self.assertEqual(self.snapshot(self.agents_md, claude_md), before)
        data = self.state()
        self.assertEqual(data["instructions"], "managed")
        self.assertNotIn("cooperative_instructions", data)
        self.assertEqual(data["agents"], ["claude", "codex"])
        claude_settings = json.loads((self.claude / "settings.json").read_text())
        self.assertIn(data["claude_command"], json.dumps(claude_settings["hooks"]))
        codex_hooks = json.loads((self.codex / "hooks.json").read_text())
        self.assertIn(data["codex_command"], json.dumps(codex_hooks))
        # update / partial uninstall / uninstall all keep the persisted mode.
        self.run_installer("update")
        self.run_installer("uninstall", agents=["claude"])
        self.assertEqual(self.state()["instructions"], "managed")
        self.run_installer("uninstall")
        self.assertEqual(self.snapshot(self.agents_md, claude_md), before)
        self.assertEqual(self.agents_md.read_bytes(), content)
        self.assertEqual(self.state()["instructions"], "managed")
        self.assertFalse((self.home / ".local/bin/agent-notify").exists())

    def test_managed_requires_fragment_and_changes_nothing_when_missing(self):
        self.host_file(with_fragment=False)
        before = self.snapshot(self.agents_md)
        with self.assertRaisesRegex(ValueError, "Managed instructions"):
            self.run_installer(agents=["codex"], instructions="managed")
        self.assertEqual(self.snapshot(self.agents_md), before)
        self.assertFalse((notify.state_path() / "installation.json").exists())
        self.assertFalse((self.codex / "hooks.json").exists())
        # A changed (stale) copy of the fragment is also refused.
        self.agents_md.write_bytes(HOST_TEXT + self.block.replace(b"Do not send", b"Never send") + TAIL_TEXT)
        with self.assertRaisesRegex(ValueError, "Managed instructions"):
            self.run_installer(agents=["codex"], instructions="managed")
        # Two copies are ambiguous and refused.
        self.agents_md.write_bytes(self.block + HOST_TEXT + self.block)
        with self.assertRaisesRegex(ValueError, "Managed instructions"):
            self.run_installer(agents=["codex"], instructions="managed")

    def test_managed_reads_through_symlink_and_detects_missing_target(self):
        release = self.root / "release" / "GLOBAL.md"
        release.parent.mkdir()
        release.write_bytes(HOST_TEXT + self.block)
        self.agents_md.symlink_to(release)
        self.run_installer(agents=["codex"], instructions="managed")
        self.assertEqual(release.read_bytes(), HOST_TEXT + self.block)
        release.unlink()  # dangling link: must fail loudly, not proceed or recreate
        with self.assertRaisesRegex(ValueError, "Managed instructions"):
            self.run_installer("update")
        self.assertTrue(self.agents_md.is_symlink())
        self.assertFalse(release.exists())

    def test_managed_override_precedence(self):
        self.host_file()
        override = self.codex / "AGENTS.override.md"
        override.write_bytes(b"   \n")  # whitespace-only: Codex falls back to AGENTS.md
        self.run_installer(agents=["codex"], instructions="managed")
        override.write_bytes(b"Override without the fragment\n")
        with self.assertRaisesRegex(ValueError, "AGENTS.override.md"):
            self.run_installer("update")
        self.assertEqual(override.read_bytes(), b"Override without the fragment\n")

    def test_managed_claude_import_and_standalone_claude_file(self):
        self.host_file()
        claude_md = self.claude / "CLAUDE.md"
        claude_md.write_text(f"@{self.agents_md}\n")
        self.run_installer(agents=["claude"], instructions="managed")
        self.assertEqual(claude_md.read_text(), f"@{self.agents_md}\n")
        # Without the import, Claude's own file must carry the fragment.
        claude_md.write_text("Independent Claude rules\n")
        with self.assertRaisesRegex(ValueError, "CLAUDE.md"):
            self.run_installer("update")
        claude_md.write_bytes(b"Independent Claude rules\n" + self.block)
        self.run_installer("update")
        self.assertEqual(claude_md.read_bytes(), b"Independent Claude rules\n" + self.block)

    def test_transition_standalone_to_managed_and_back(self):
        self.agents_md.write_bytes(b"Host rules\n")
        self.run_installer(agents=["codex"])
        installed = self.agents_md.read_bytes()
        self.assertEqual(installed, self.block + b"Host rules\n")
        self.run_installer("update", instructions="managed")
        self.assertEqual(self.agents_md.read_bytes(), installed)  # nothing removed or reordered
        data = self.state()
        self.assertNotIn("cooperative_instructions", data)
        self.assertIn(str(self.agents_md.resolve()), data["released_cooperative_instructions"])
        self.assertIn("Released cooperative-instruction ownership", self.output.getvalue())
        self.run_installer("uninstall")
        self.assertEqual(self.agents_md.read_bytes(), installed)  # still host-owned
        # Explicitly returning to standalone resumes the previous contract.
        self.run_installer(agents=["codex"], instructions="standalone")
        self.assertEqual(self.state()["instructions"], "standalone")
        self.assertNotIn("released_cooperative_instructions", self.state())
        self.run_installer("uninstall")
        self.assertEqual(self.agents_md.read_bytes(), b"Host rules\n")

    def test_managed_keeps_legacy_block_and_stale_metadata_untouched(self):
        legacy = f"{install.START}\nold\n{install.END}\n".encode()
        self.agents_md.write_bytes(legacy + HOST_TEXT + self.block)
        stale = self.root / "gone" / "AGENTS.md"
        state = notify.state_path()
        state.mkdir(parents=True)
        (state / "installation.json").write_text(json.dumps({
            "agents": [], "legacy": {}, "systemd": False,
            "cooperative_instructions": {str(stale): True}}))
        self.run_installer(agents=["codex"], instructions="managed")
        self.assertEqual(self.agents_md.read_bytes(), legacy + HOST_TEXT + self.block)
        self.assertFalse(stale.exists())
        self.assertIn("Left the legacy agent-notify block", self.output.getvalue())
        self.assertEqual(self.state()["released_cooperative_instructions"], {str(stale): True})

    def test_managed_failure_rollback_never_touches_host_file(self):
        self.host_file()
        self.claude_import()
        before = self.snapshot(self.agents_md)
        settings = self.claude / "settings.json"
        settings.write_text('{"theme": "x"}')
        with patch.object(install, "edit_codex", side_effect=ValueError("simulated failure")), \
                self.assertRaisesRegex(ValueError, "simulated"):
            self.run_installer(instructions="managed")
        self.assertEqual(self.snapshot(self.agents_md), before)
        self.assertEqual(settings.read_text(), '{"theme": "x"}')

    def test_scheduler_is_independent_of_instruction_mode(self):
        self.host_file()
        self.run_installer(agents=["codex"], instructions="managed")
        with patch.object(install, "systemctl"), patch.object(install.subprocess, "run"):
            install.configure(argparse.Namespace(action="scheduler-install", agents=None, no_systemd=None,
                                                 legacy_env=None))
        self.assertTrue((notify.state_path() / "scheduler-installation.json").is_file())
        self.assertEqual(self.state()["instructions"], "managed")


if __name__ == "__main__":
    unittest.main()
