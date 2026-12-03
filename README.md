# Agent Notify

Agent Notify sends Pushover alerts for entire assignments that finish and for account usage limits that end a turn. It supports interactive Claude Code and Codex CLI sessions on Linux. Each notification names the agent, project, and host. It includes a short completion summary or quota reset and intervention details when available.

Claude Code calls a local hook command. A user service reads structured Codex rollout records. Both adapters use the same Python delivery code and SQLite deduplication store. The installer adds a user-level integration for either or both agents. It does not wrap the agent executables or depend on tmux.

## Install on another machine

Install Python 3.11 or newer, Git, and the agent CLI or CLIs you use. Codex normally uses a running systemd user manager. Both integrations require outbound HTTPS to Pushover. The watcher uses the local Codex CLI rollout format. The checked versions are Codex CLI 0.173.0 and Claude Code 2.1.335.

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

Use the configuration path printed by the installer if you have customized XDG paths. Launch new agent sessions after installation.

## Configuration and credentials

The installer creates the private file with mode `0600`. Keep the Pushover keys there, outside the repository. The example has blank placeholders. Supply keys through your editor to keep them out of shell history and process arguments. The installer uses the configured `CODEX_HOME` and `CLAUDE_CONFIG_DIR` if present. Use the same environment when installing, updating, running diagnostics, or launching an agent. The command is installed in `~/.local/bin`.

In the `agents` object, set `completion`, `usage_limit`, or `include_summary` to `false` for an agent as desired. All default to `true`. Changes to these options apply when the corresponding notification or Claude prompt hook next runs. Disabling summaries keeps assignment text out of Pushover messages. The local notification store contains only hashed event identities and expiration timestamps. The watcher reads agent logs in place and does not copy them.

## How detection works

- **Claude Code** uses `UserPromptSubmit` to add the completion instructions and `Stop` to check the main agent's final message. It suppresses completion while Claude reports background tasks or scheduled wakeups. `StopFailure` reports a terminal API failure. Its generic rate-limit type includes temporary request limits, so the adapter requires recognized account quota or credit evidence. Claude transcript metadata supplies a prompt ID when the hook does not provide a turn ID. A configured `Monitor`, subagent, teammate, SDK invocation, or print-mode call does not generate a notification through this integration.
- **Codex** uses a short managed block in the effective global `AGENTS.md` or `AGENTS.override.md` to teach the completion protocol. The watcher reads terminal turn records from `$CODEX_HOME/sessions`. A top-level CLI turn needs an explicit `usage_limit_exceeded` error or a successful final message with the completion marker. The watcher ignores temporary throttling, context compaction, subagent and exec sources, aborted turns, and intermediate records. It also watches already-running sessions that continue appending supported records.
- **Both agents** use the standalone final line `[[agent-notify:complete]]` as the assignment completion signal. The marker is visible in the final response. It is omitted from the push. Ordinary final responses, clarifications, partial work, retries, and tool progress stay silent. Git worktree roots provide the project names. Session and turn identities keep parallel local terminals distinct.

Delivery deduplicates before contacting Pushover. Repeated quota failures for the same session and reset window are suppressed. A missing reset uses a 30-minute window. Completion identities are retained for 30 days. A transport failure can drop an alert because an ambiguous network response might already have delivered it.

## Update, uninstall, and rollback

After updating the Git checkout, run:

```sh
cd "$HOME/git/agent-notify"
./install.sh update
"$HOME/.local/bin/agent-notify" doctor
```

For bundle-based updates, recreate and transfer the bundle, then use `git pull --ff-only "$HOME/agent-notify.bundle" main` inside the destination checkout before running the installer. An update recopies the runtime and restarts its user service when needed. It does not restart an agent session.

Run `./install.sh uninstall` to remove the installed agents, or add `--agents claude` or `--agents codex` to remove just one. Private configuration, backups, and the deduplication database are retained. Stop a foreground watcher manually if you used `--no-systemd`. Restart agents to reload changed registrations and instruction files.

For a machine using the original `codex-notify-wrapper.sh` and `claude-notify-wrapper.sh` integrations, migrate with:

```sh
./install.sh install --agents codex claude --legacy-env /absolute/path/to/private-legacy-env
```

The importer reads literal values for `NOTIFY_PUSHOVER_APP_TOKEN` and `NOTIFY_PUSHOVER_MALACHI_USER_KEY` without sourcing the file. It leaves that file in place, fills missing Pushover keys, and backs up legacy scripts and relevant agent settings under `$XDG_STATE_HOME/agent-notify/backups` (default `~/.local/state/agent-notify/backups`). The known wrapper paths become silent shims so an already-running agent using its cached hook does not cause duplicate notifications. The original Python scripts are preserved. Migration removes the isolated inline Codex legacy Stop group when it can prove no other configuration changes. Existing Claude legacy hook entries and mixed Codex groups can still reference the silent shims.

Run `./install.sh rollback` to remove the new integrations and restore the original wrappers and isolated Codex hook. If Codex TOML was edited after migration, the rollback protects those edits and reports the private snapshot path for manual merging. Restart agent sessions to reload restored hooks. The backup manifest records original target paths and file modes. Keep backups private.

## Test and diagnose

```sh
python3 -m unittest discover -s tests -v
"$HOME/.local/bin/agent-notify" doctor
"$HOME/.local/bin/agent-notify" test
```

Automated tests use synthetic inputs and a mocked Pushover transport. The installer tests use isolated temporary directories. The test command sends an actual Pushover message and confirms that the API accepted it. To verify completion end to end, open a fresh interactive session and give it a short, explicit assignment that can finish in one turn. Confirm the final marker and check the device after the agent returns control. Do not spend down your usage allowance to verify quota detection.

For missing Codex alerts, check `systemctl --user status agent-notify-codex.service` and `journalctl --user -u agent-notify-codex.service`. Check that Codex still writes local rollout records under the configured home. For Claude, check that the command hooks appear in `/hooks`, that user hooks are allowed, and that the session has reloaded them. If the test command fails, verify private file mode, both Pushover keys, outbound HTTPS, and any host proxy requirements. Run diagnostics as the same user that runs the CLI.

## Limitations

The agents do not expose a universal event for the semantic end of an assignment. They can omit the marker or emit it prematurely. Other Claude Stop hooks can continue a turn after our hook observes it. Managed, plugin, IDE, cloud, and non-interactive execution modes may have different rules or schemas. A Codex session using a different history backend without supported JSONL records is outside watcher coverage. Watcher startup skips pre-install events and recovers at most five minutes of downtime. Agent UI reset strings may use the host's local time when no zone is supplied. Ambiguous Claude API errors without positive quota evidence are suppressed. The watcher needs to be running for prompt delivery.

Agent documentation: [Codex hooks](https://developers.openai.com/codex/hooks), [Codex error protocol](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/error.rs), [Claude Code hooks](https://code.claude.com/docs/en/hooks).
