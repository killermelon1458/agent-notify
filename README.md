# Agent Notify

Agent Notify sends Pushover alerts when Codex invokes its native Stop hook, when Claude Code signals assignment completion, and when a blocking account usage limit ends a turn. It supports interactive Claude Code and Codex CLI sessions on Linux. Each notification names the agent, project, and host. It includes a short completion summary or quota reset and intervention details when available.

Both agents call local hook commands. A user service reads structured Codex rollout records for account quota failures. Both adapters use the same Python delivery code and SQLite deduplication store. The installer adds a user-level integration for either or both agents. It does not wrap the agent executables or depend on tmux.

## Install on another machine

Install Python 3.11 or newer, Git, and the agent CLI or CLIs you use. Codex normally uses a running systemd user manager. Both integrations require outbound HTTPS to Pushover. The watcher uses the local Codex CLI rollout format. The checked versions are Codex CLI 0.174.0 and Claude Code 2.1.335.

To transfer a private copy of this repository without publishing it, run on the source machine:

```sh
git -C "$HOME/git/agent-notify" bundle create "$HOME/agent-notify.bundle" main
```

Transfer that file to the destination machine's home directory. On the destination, run:

```sh
mkdir -p "$HOME/git"
git clone --branch main "$HOME/agent-notify.bundle" "$HOME/git/agent-notify"
cd "$HOME/git/agent-notify"
./install.sh install --agents codex claude
```

For one integration, pass either `--agents codex` or `--agents claude`. On a machine without a systemd user manager, add `--no-systemd` when installing Codex. The installer prints the foreground watcher command for your paths. Run it in a persistent shell, tmux pane, or a user supervisor. Re-running installation adds the selected agents and preserves previously installed integrations and private configuration.

Set your Pushover application token and user key in the private configuration. On a default XDG setup:

```sh
${EDITOR:-vi} "${XDG_CONFIG_HOME:-$HOME/.config}/agent-notify/config.json"
"$HOME/.local/bin/agent-notify" doctor
"$HOME/.local/bin/agent-notify" test
```

Use the configuration path printed by the installer if you have customized XDG paths. Start a fresh Codex client, open `/hooks`, and review and trust the Agent Notify `Stop` command from the global `hooks.json`. If Codex reports a changed definition after an update, review it again. Start a fresh client or resume an existing thread in a new client to load the new hooks. For startup before login, verify that the user service is enabled and the account has systemd lingering. The installer does not set lingering.

## Configuration and credentials

The installer creates the private file with mode `0600`. Keep the Pushover keys there, outside the repository. The example has blank placeholders. Supply keys through your editor to keep them out of shell history and process arguments. The installer uses the configured `CODEX_HOME` and `CLAUDE_CONFIG_DIR` if present. Use the same environment when installing, updating, running diagnostics, or launching an agent. The command is installed in `~/.local/bin`.

In the `agents` object, set `completion`, `usage_limit`, or `include_summary` to `false` for an agent as desired. All default to `true`. Changes to these options apply when the corresponding notification or Claude prompt hook next runs. Disabling summaries keeps assignment text out of Pushover messages. The local notification store contains only hashed event identities and expiration timestamps. The watcher reads agent logs in place and does not copy them.

## How detection works

- **Claude Code** uses `UserPromptSubmit` to add the completion instructions and `Stop` to check the main agent's final message. It suppresses completion while Claude reports background tasks or scheduled wakeups. `StopFailure` reports a terminal API failure. Its generic rate-limit type includes temporary request limits, so the adapter requires recognized account quota or credit evidence. Claude transcript metadata supplies a prompt ID when the hook does not provide a turn ID. A configured `Monitor`, subagent, teammate, SDK invocation, or print-mode call does not generate a notification through this integration.
- **Codex** uses the global native `Stop` hook. Partial handoffs can notify when Codex invokes Stop. The hook uses no response marker or prompt instruction. When the hook provides a local transcript path, a detached process waits for the matching terminal session and turn record. It suppresses interrupted and failed turns, and the quota route takes precedence for a blocking usage limit. If Codex supplies no transcript path, delivery follows the native Stop directly.
- **Codex quota watcher** reads terminal records from `$CODEX_HOME/sessions`. It accepts a structured `usage_limit_exceeded` failure for a root interactive CLI turn. It skips ordinary completions, temporary throttling, context compaction, subagents, exec sources, and intermediate records. A quota event seen by both the watcher and Stop resolver uses the same shared reservation.
- **Both integrations** use the Git worktree root as the project name when available. Session and turn identities distinguish parallel local terminals.

Delivery deduplicates before contacting Pushover. Repeated quota failures for the same session and reset window are suppressed. A missing reset uses a 30-minute window. Completion identities are retained for 30 days. A transport failure can drop an alert because an ambiguous network response might already have delivered it.

## Update, uninstall, and rollback

After updating the Git checkout, run:

```sh
cd "$HOME/git/agent-notify"
./install.sh update
"$HOME/.local/bin/agent-notify" doctor
```

For bundle-based updates, recreate and transfer the bundle, then use `git pull --ff-only "$HOME/agent-notify.bundle" main` inside the destination checkout before running the installer. An update recopies the runtime and restarts its user service when needed. The Codex restoration upgrade appends the managed Stop hook to the global `hooks.json` and removes the managed instruction block from the previously recorded instruction file. It does not restart an agent session.

Run `./install.sh uninstall` to remove the installed agents, or add `--agents claude` or `--agents codex` to remove just one. Private configuration, backups, and the deduplication database are retained. Stop a foreground watcher manually if you used `--no-systemd`. Restart agents to reload changed registrations and instruction files.

For a machine using the original `codex-notify-wrapper.sh` and `claude-notify-wrapper.sh` integrations, migrate with:

```sh
./install.sh install --agents codex claude --legacy-env /absolute/path/to/private-legacy-env
```

The importer reads literal values for `NOTIFY_PUSHOVER_APP_TOKEN` and `NOTIFY_PUSHOVER_MALACHI_USER_KEY` without sourcing the file. It leaves that file in place, fills missing Pushover keys, and backs up legacy scripts and relevant agent settings under `$XDG_STATE_HOME/agent-notify/backups` (default `~/.local/state/agent-notify/backups`). The known wrapper paths become silent shims so an already-running agent using its cached hook does not cause duplicate notifications. The original Python scripts are preserved. Migration removes the isolated inline Codex legacy Stop group when it can prove no other configuration changes. Existing Claude legacy hook entries and mixed Codex groups can still reference the silent shims.

Run `./install.sh rollback` to remove the new integrations and restore the original wrappers and isolated Codex hook. If Codex TOML was edited after migration, the rollback protects those edits and reports the private snapshot path for manual merging. Restart agent sessions to reload restored hooks. The backup manifest records original target paths and file modes. Keep backups private.

To reverse just the native Stop upgrade, use the **Backup snapshot** printed by that update. Restore the prior runtime, service unit, installation metadata, and managed instruction file from the manifest with their original modes. Remove the managed Stop registration from `hooks.json` (or restore the previous file if it has not changed). Merge post-upgrade config edits rather than replacing them with the snapshot wholesale. The old Codex hook trust entry can remain dormant. Reload the user service with `systemctl --user daemon-reload` and restart `agent-notify-codex.service`; open a new Codex client to reload the prior global instructions. Leave the Pushover config and event database in place.

## Test and diagnose

```sh
python3 -m unittest discover -s tests -v
"$HOME/.local/bin/agent-notify" doctor
"$HOME/.local/bin/agent-notify" test
```

Automated tests use synthetic inputs and a mocked Pushover transport. The installer tests use isolated temporary directories. The test command sends an actual Pushover message and confirms that the API accepted it. To verify completion end to end, open a fresh interactive session and give it a short, explicit assignment that can finish in one turn. Check the device after the agent returns control. Claude completion uses its final marker; Codex completion comes from its native hook. Do not spend down your usage allowance to verify quota detection.

For missing Codex alerts, check the Stop hook and its trust in `/hooks`. For Codex quota alerts, check `systemctl --user status agent-notify-codex.service` and `journalctl --user -u agent-notify-codex.service`. Check that Codex still writes local rollout records under the configured home. For Claude, check that the command hooks appear in `/hooks`, that user hooks are allowed, and that the session has reloaded them. If the test command fails, verify private file mode, both Pushover keys, outbound HTTPS, and any host proxy requirements. Run diagnostics as the same user that runs the CLI.

## Limitations

Claude can omit its completion marker or emit it prematurely. Other Claude Stop hooks can continue a turn after Agent Notify observes it. Codex Stop describes the application's handoff, which can occur before an assignment is fully finished. For a local rollout, the resolver waits up to two minutes for the terminal record after Stop and skips delivery if the record is still missing. This prevents an early completion alert when another Stop hook continues the turn and a later request hits quota. Managed, plugin, IDE, cloud, and non-interactive execution modes may have different rules or schemas. A Codex session using a different history backend without supported JSONL records is outside watcher coverage. Watcher startup skips pre-install events and recovers at most five minutes of downtime. Agent UI reset strings may use the host's local time when no zone is supplied. Ambiguous Claude API errors without positive quota evidence are suppressed. The watcher needs to be running for prompt delivery of quota failures that do not invoke Stop.

Agent documentation: [Codex hooks](https://developers.openai.com/codex/hooks), [Codex error protocol](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/error.rs), [Claude Code hooks](https://code.claude.com/docs/en/hooks).
