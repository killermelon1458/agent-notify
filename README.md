# Agent Notify

Agent Notify sends Pushover alerts when Codex invokes its native Stop hook, when Claude Code signals assignment completion, and when a blocking account usage limit ends a turn. Claude owner-intervention alerts are also available as an opt-in category. It supports interactive Claude Code and Codex CLI sessions on Linux. Each notification names the agent, project, and host. It includes a short completion summary or quota reset and intervention details when available.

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

In the `agents` object, set `completion`, `usage_limit`, or `include_summary` to `false` for an agent as desired. These settings default to `true`. Set `agents.claude.owner_intervention` to `true` to receive supported owner-intervention alerts; it defaults to `false`, including when the key is absent from an existing configuration. `owner_intervention` is Claude-only; configuration validation rejects `agents.codex.owner_intervention`. Changes apply when the corresponding notification or Claude prompt hook next runs. Disabling summaries keeps assignment text out of Pushover messages. The local notification store contains only hashed event identities and expiration timestamps. The watcher reads agent logs in place and does not copy them.

```json
{
  "agents": {
    "claude": {
      "completion": true,
      "usage_limit": true,
      "owner_intervention": false,
      "include_summary": true
    }
  }
}
```

## How detection works

- **Claude Code** uses `UserPromptSubmit` to add the completion instructions and `Stop` to check the main agent's final message. It suppresses completion while Claude reports background tasks or scheduled wakeups. `StopFailure` reports a terminal API failure. Its generic rate-limit type includes temporary request limits, so the adapter requires recognized account quota or credit evidence. Claude transcript metadata supplies a prompt ID when the hook does not provide a turn ID. A configured `Monitor`, subagent, teammate, SDK invocation, or print-mode call does not generate a notification through this integration. `agent_type` alone does not classify an `--agent` main session as a child.
- **Claude owner intervention** is separately opt-in. It uses Claude's waited `Notification` types `permission_prompt`, `elicitation_dialog`, and `elicitation_url_dialog`. The documented permission notification fires after a tool-permission or sandbox-network prompt has waited about six seconds; MCP form and URL elicitation notifications also wait about six seconds without user input. Independent native qualification on Claude Code 2.1.346 observed that both tool-permission requests and `AskUserQuestion` produce `permission_prompt`; MCP form and URL dialogs produced their corresponding waited notifications. All 11 qualifying dialog episodes notified after about six seconds, while quickly resolved and auto-allowed requests stayed silent. These command hooks are asynchronous, so Pushover delivery does not hold up the prompt. Terminal `StopFailure` events for explicit authentication, organization-access, account-hold, or cloud-credential failures also qualify, independently of interactive waiting. Messages contain only fixed safe summaries, never tool arguments, question text, MCP server names, URLs, notification text, or raw error details. Idle and background-session notices, progress, completion, quota failures, and child-agent events do not produce owner-intervention alerts. The native qualification used a fake delivery sink, not Pushover; sandbox-network-specific behavior and device receipt remain unverified.
- **Codex** uses the global native `Stop` hook. Partial handoffs can notify when Codex invokes Stop. The hook uses no response marker or prompt instruction. When the hook provides a local transcript path, a detached process waits for the matching terminal session and turn record. It suppresses interrupted and failed turns, and the quota route takes precedence for a blocking usage limit. If Codex supplies no transcript path, delivery follows the native Stop directly.
- **Codex quota watcher** reads terminal records from `$CODEX_HOME/sessions`. It accepts a structured `usage_limit_exceeded` failure for a root interactive CLI turn. It skips ordinary completions, temporary throttling, context compaction, subagents, exec sources, and intermediate records. A quota event seen by both the watcher and Stop resolver uses the same shared reservation.
- **Both integrations** use the Git worktree root as the project name when available. Session and turn identities distinguish parallel local terminals.

Delivery deduplicates before contacting Pushover. Repeated quota failures for the same session and reset window are suppressed. A missing reset uses a 30-minute window. Owner-intervention notifications use Claude's optional `prompt_id` plus notification type: each type can alert once per prompt, and the same type can alert again on a later prompt. This intentionally coalesces a distinct blocker of the same type within one prompt (for example, a permission request followed by `AskUserQuestion`); different notification types remain independent. If `prompt_id` is absent, a same-session/type fallback expires after 30 minutes. The database stores only hashed identities and expirations.

Only asynchronous, waited `Notification` events retry, and only when connection setup is proven to have failed before the POST was written. They get at most three attempts with 15-second and 30-second backoffs, within an intended 60-second retry budget. The registered async hook timeout is 75 seconds; [Claude Code does not enforce `timeout` on async command hooks](https://code.claude.com/docs/en/hooks#configure-an-async-hook). The transport uses a five-second socket timeout, but DNS resolution or another unbounded operation can exceed the intended budget, so this is not a hard end-to-end deadline. Terminal `StopFailure` owner alerts remain synchronous and single-attempt. Provider rejection releases the reservation; exhausted definite connection failures release it after the whole retry sequence. Send/read failures, HTTP 5xx, malformed responses, and other ambiguous outcomes are never retried and retain their reservation because the provider may already have accepted the message. Delivery is not exactly-once.

Final owner-intervention failures are recorded at `$XDG_STATE_HOME/agent-notify/owner-intervention-failures.jsonl` (default `~/.local/state/agent-notify/owner-intervention-failures.jsonl`). The bounded log retains up to 500 records and 256 KiB in the private state directory; it records only UTC time, fixed source/category/classification, and attempt count—never payloads, prompt or session IDs, raw exceptions, or credentials. Inspect it with `tail -n 20 "${XDG_STATE_HOME:-$HOME/.local/state}/agent-notify/owner-intervention-failures.jsonl"`. A diagnostic write failure does not alter notification or deduplication decisions.

## Update, uninstall, and rollback

After updating the Git checkout, run:

```sh
cd "$HOME/git/agent-notify"
./install.sh update
"$HOME/.local/bin/agent-notify" doctor
```

For bundle-based updates, recreate and transfer the bundle, then use `git pull --ff-only "$HOME/agent-notify.bundle" main` inside the destination checkout before running the installer. An update recopies the runtime and restarts its user service when needed. The Codex restoration upgrade appends the managed Stop hook to the global `hooks.json` and removes the managed instruction block from the previously recorded instruction file. It does not restart an agent session. With `--instructions managed` (see [Instruction modes](#instruction-modes)) the installer edits no instruction file at all.

Run `./install.sh uninstall` to remove the installed agents, or add `--agents claude` or `--agents codex` to remove just one. Private configuration, backups, and the deduplication database are retained. Stop a foreground watcher manually if you used `--no-systemd`. Restart agents to reload changed registrations and instruction files.

Before downgrading to a runtime that predates `agents.claude.owner_intervention` validation, remove that key from the private configuration. Older runtimes reject the unknown setting, which can prevent all Agent Notify categories from running. Keep the other settings, Pushover credentials, and event database.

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

For missing Codex alerts, check the Stop hook and its trust in `/hooks`. For Codex quota alerts, check `systemctl --user status agent-notify-codex.service` and `journalctl --user -u agent-notify-codex.service`. Check that Codex still writes local rollout records under the configured home. For Claude, check that the command hooks appear in `/hooks`, that user hooks are allowed, and that the session has reloaded them. For missing Claude owner-intervention alerts, verify the three `Notification` matchers (`permission_prompt`, `elicitation_dialog`, and `elicitation_url_dialog`) are registered with `async: true`, a 75-second `timeout` field, and that `agents.claude.owner_intervention` is `true`. Use `agent-notify doctor` to check the registered matcher, async flag, and timeout. If delivery fails, inspect the bounded owner-intervention diagnostics above; then verify private file mode, both Pushover keys, outbound HTTPS, and any host proxy requirements. Run diagnostics as the same user that runs the CLI.

## Limitations

Claude can omit its completion marker or emit it prematurely. Other Claude Stop hooks can continue a turn after Agent Notify observes it. Codex Stop describes the application's handoff, which can occur before an assignment is fully finished. For a local rollout, the resolver waits up to two minutes for the terminal record after Stop and skips delivery if the record is still missing. This prevents an early completion alert when another Stop hook continues the turn and a later request hits quota. Managed, plugin, IDE, cloud, and non-interactive execution modes may have different rules or schemas. A Codex session using a different history backend without supported JSONL records is outside watcher coverage. Watcher startup skips pre-install events and recovers at most five minutes of downtime. Agent UI reset strings may use the host's local time when no zone is supplied. Ambiguous Claude API errors without positive quota evidence are suppressed. The watcher needs to be running for prompt delivery of quota failures that do not invoke Stop.

Agent documentation: [Codex hooks](https://developers.openai.com/codex/hooks), [Codex error protocol](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/error.rs), [Claude Code hooks](https://code.claude.com/docs/en/hooks).

## Cooperative notifications

A cooperative notification is an explicit send requested by the user. It can
happen immediately, at a milestone while an agent keeps working, or at a
scheduled time. Titles start with `[Requested] `. Repeated explicit sends are
separate deliveries. Automatic hook filters, settings, and deduplication are
independent.

### Commands and examples

Use `~/.local/bin/agent-notify` if the binary is outside your PATH. The public
commands accept `--help`.

```sh
agent-notify send --title 'Build' --message 'The build passed. Tests are still running.'
printf '%s\n' 'Remember to check the backup.' |
  agent-notify schedule --in 15m --title 'Backup'
agent-notify schedule --at '2027-01-05T09:30:00-06:00' --title 'Reminder' --message 'Check the report.'
agent-notify scheduled
agent-notify unschedule JOB_ID
agent-notify history --limit 20
```

`send` and `schedule` take a required `--title` and an optional `--message`.
Omit `--message` to read UTF-8 from stdin. The CLI removes one trailing LF
or CRLF from stdin. It rejects blank content, NULs, and values over 238 title
or 1,024 message Unicode characters. The prefix fits within Pushover's
250-character title limit. It does not truncate. Prefer stdin for a private body,
since command arguments may be visible in process listings and shell history.
Never include credentials in a title or body. Do not use shell evaluation to
construct messages.

`send` exits zero only after Pushover returns success and prints an attempt ID.
`schedule` prints one stable job ID after persisting the job. `scheduled` returns
JSON with pending IDs, due times, titles and bodies. `unschedule` accepts the
full ID and can cancel until the worker claims it. `history` returns JSON for
immediate and scheduled attempts and cancellations, newest first, with
`--limit` from 1 to 1,000 (default 50). Outcomes distinguish `accepted`,
`failed`, `unknown`, `sending`, and `cancelled`. Acceptance is the provider's
acknowledgment, not verification that a device displayed the message.

### Installation and agent discovery

```sh
./install.sh update
./install.sh scheduler-install
systemctl --user status agent-notify-scheduled.timer
loginctl show-user "$USER" -p Linger
```

For a new installation run `./install.sh install` before
`scheduler-install`. Timer setup is separate and optional. `send` works
without it. Run the scheduler installer again after changing XDG paths or to
refresh its unit definitions. For delivery before login and after logout,
the user manager must run with lingering enabled. Obtain authorization to run
`loginctl enable-linger "$USER"` if required by the machine's policy.

The installer adds the same short instructions to each selected agent's
effective global file. When Claude's global `CLAUDE.md` has a leading
`@...` import of Codex's effective instructions and both are selected, it
manages a single shared block. Open fresh agent sessions to pick up the block.
Agents can discover the CLI through these instructions and read command help.
A separate skill or MCP server adds another discovery surface for this small
interface, so neither is required.

#### Instruction modes

The short instructions have one source, [`instructions/cooperative.md`](instructions/cooperative.md),
including its begin and end markers. `./install.sh print-instructions` prints
it exactly. The installer has two modes for the agent instruction files, and
it remembers the chosen mode for later `update`, `uninstall` and `rollback`
runs:

- `--instructions standalone` (the default for a new installation) keeps the
  behavior described above. The installer prepends the block to each selected
  agent's effective file and removes it again on uninstall. If that file is a
  symbolic link, the installer stops rather than write into the link target,
  which may belong to another tool. Pass `--follow-instruction-symlinks` to
  write the target intentionally.
- `--instructions managed` is for machines where another tool or repository
  owns the global instructions. The installer never writes, removes or
  reorders any instruction file, through links or otherwise, and transaction
  rollback never touches one. It still manages hooks, permissions, the
  watcher and the scheduler. Before changing anything it checks, read-only,
  that each selected agent's effective file contains the fragment exactly
  once and unchanged: Codex's non-empty `AGENTS.override.md` or `AGENTS.md`,
  and Claude's `CLAUDE.md` directly or through a simple leading `@` import of
  that Codex file. A missing, unreadable, dangling, duplicated or stale copy
  stops the installation with an error. Other import layouts are not
  followed, so include the fragment directly in such a file.

Switching an existing standalone installation with
`update --instructions managed` releases ownership without editing any file.
The block stays where it is, the host becomes responsible for it, and the
previous ownership record is kept under `released_cooperative_instructions`
in the installation metadata. A legacy `agent-notify:begin` block is also
left in place, with a message. `update --instructions standalone` returns to
the default behavior.

For “notify me when the build finishes,” the agent waits for or observes the
build, invokes `send`, then continues the remaining work. For “send this
reminder tomorrow,” it queues the predetermined text. The timer cannot perform
future agent work, gather future facts, or monitor conditions.

### Scheduling, persistence, and failures

Use `--in 30s`, `--in 15m`, `--in 2h`, or `--in 1d` for elapsed time
(`1d` is 24 hours). Use `--at YYYY-MM-DDTHH:MM[:SS]Z` or an explicit
offset such as `-06:00` for wall-clock time. The offset selects the occurrence
during a daylight-saving overlap. Convert the intended local time using the
offset in effect on that date. Times are stored and displayed in UTC, and jobs
can be scheduled up to 366 days ahead.

Scheduling requires SQLite 3.35 or later through Python’s standard library.
A persistent systemd user calendar timer checks at each UTC minute boundary,
with a one-second accuracy window. Under normal load, expect delivery on the
next minute tick after the due time, plus network latency. The worker processes
up to 20 jobs per tick. It loads the installed default private configuration at
delivery time. Scheduling uses the same XDG configuration and state paths used
to install the timer. Queue submission works from sandboxes without access to the
user systemd bus. A job ID confirms persistence, even if the installed timer is
temporarily stopped. Check timer health separately with `doctor` outside the sandbox.
`send` also accepts the global `--config PATH` option.
Pending jobs survive agent exit, terminal closure, SSH logout, and an ordinary
reboot. Overdue jobs are picked up on the next available timer run, including
after downtime. The timer does not wake a sleeping machine.

The worker makes one provider attempt per claimed job. Failed or ambiguous
attempts are recorded and are not automatically retried. After interruption,
the next worker marks the interrupted attempt unknown. Check the device before
resending an unknown delivery. Inspect `history`, `agent-notify doctor`,
and `journalctl --user -u agent-notify-scheduled.service` to diagnose problems.
The worker processes messages as data, without a shell or model invocation.
Pending content is stored in a private SQLite database under
`$XDG_STATE_HOME/agent-notify/cooperative` (default `~/.local/state`).
Completed and cancelled history retains metadata and outcomes without message
content. Provider credentials are never written to the queue or service unit.

### Removal and rollback

`./install.sh scheduler-remove` disables the timer and removes its managed
units while retaining queued jobs and history. Re-enabling the timer can send
retained overdue jobs. Cancel unwanted jobs first. An already claimed job
may still finish. `./install.sh uninstall` removes the instructions for the
selected agent integrations. If the scheduler is installed, the runtime
stays available until the timer is removed and uninstall is run again.

To roll back the cooperative upgrade only, remove its scheduler first, then
restore the runtime, installation metadata, and global instruction file changes
from the upgrade's private snapshot. Preserve any later unrelated edits and
the cooperative queue, credentials, and automatic event database. Reload and
restart the existing automatic watcher after restoring its runtime, then
open fresh agent sessions. If Codex requests a new trust review, use `/hooks`.

### Codex permissions for cooperative commands

With a restricted Codex sandbox, the automatic Stop hook can deliver even when
a cooperative shell command cannot open a network socket or write the private
queue. The installed executable uses `/usr/bin/python3 -I` (Python 3.11 or
later) so the command does not load Python modules from the working directory,
`PYTHONPATH`, or the user site. Keep it and its parent directories writable
only by trusted accounts. Review changes to that executable before updating an
installation with a persistent allow rule.

If you authorize cooperative sends and queue access, add this rule to a
**separate** `agent-notify.rules` file under `${CODEX_HOME:-$HOME/.codex}/rules/`.
Replace the executable path with the literal absolute installation path. Leave
existing rules in place.

```python
prefix_rule(
    pattern=["/home/YOUR_USER/.local/bin/agent-notify",
             ["send", "schedule", "scheduled", "unschedule", "history"]],
    decision="allow",
    justification="Use the installed Agent Notify cooperative commands",
)
```

Restart the Codex client to load the rule. Use the literal absolute executable
path in a standalone invocation. Tilde expansion, environment assignments,
pipelines, and other shell expressions can prevent a match. Use `--message`
for these standalone calls. A matching Codex rule runs the invocation outside
the sandbox. This rule covers the five named commands and their arguments,
including the ability to read pending message text. It does not authorize a
shell, an interpreter, another executable, or Agent Notify's automatic or
administrative commands. Placing a global `--config` option before the subcommand
does not match this rule. Keep the existing Codex sandbox and approval policy.

Check the rule before use with `codex execpolicy check --rules PATH_TO_RULES
-- /absolute/path/to/agent-notify send --help`. Remove the separate rules file
to revoke this authorization, including before uninstalling or rolling back
to a runtime that does not use the isolated interpreter.

Claude uses its normal Bash permission policy. If manual prompts or headless
execution block an otherwise working installation, add individual permission
entries to the existing global `permissions.allow` list in `settings.json`.
For example, `Bash(/home/YOUR_USER/.local/bin/agent-notify send *)` allows only
the send subcommand for that spelling. Repeat for the other four cooperative
subcommands you authorize. If Claude uses the literal `~/.local/bin/agent-notify`
spelling, use that prefix for equivalent rules. Keep existing ask, deny, and
sandbox policies. These rules grant tool approval and do not configure network
access. Remove just the added entries to revoke them.

A cooperative delivery marked `failed` with “Request was not sent” stopped
during HTTPS connection setup. For a sandbox denial check the command path and
approval rule. For other connection failures check DNS, TLS, proxy configuration,
and connectivity. A timeout, disconnect, or unreadable response after connection
setup may leave delivery `unknown`. Check the device before resending.

## Account usage thresholds and actions

`agent-notify usage` reports cached usage, observation age, reset timestamps
(Unix seconds), configured rules, fired thresholds in each current period,
and recent action outcomes. It performs no network request and creates no
state. An empty or stale window is not a current measurement. Usage
notifications and commands are off until you configure rules in the existing
private `config.json`. The ordinary terminal quota alert is unchanged.

### Usage sources

- **Codex 0.174.0:** The existing watcher checks local CLI, exec, and supported
  editor rollout records every two seconds for structured
  `event_msg / token_count / rate_limits` snapshots. It uses reported
  percentages and window lengths, never raw token counts. The watcher can
  replay up to five minutes of recent records on restart. Terminal quota
  notification filtering still applies only to its original interactive
  CLI source. Codex's supported App Server `account/rateLimits/read` can
  refresh account data separately and reports `rateLimitsByLimitId`.
  Agent Notify can read that API on demand or through opt-in background
  monitoring. Neither path starts a model turn.
- **Claude Code 2.1.340:** The optional status-line callback reads
  `rate_limits.five_hour` and `rate_limits.seven_day` when the installed
  client supplies them, typically after the first API response on an
  eligible subscription. A callback time records when Claude displayed the
  snapshot, which can be cached. Claude does not supply account or bucket
  identity in these fields. Use a separate profile or set a distinct
  `usage.claude_pool` label when changing accounts. The installer leaves
  your existing status line alone. To opt in, add this to Claude's
  `settings.json` if you do not already have a status line, or have your
  existing status-line script forward a copy of its input and discard the
  adapter's stdout. Keep your own script's usual rendering.

```json
{
  "statusLine": {
    "type": "command",
    "command": "/home/YOUR_USER/.local/bin/agent-notify usage-statusline"
  }
}
```

Use the actual installation path. If your automatic integration uses a
non-default config path, pass the same `--config` before `usage-statusline`.
The adapter optionally prints the available percentages and discards all
input except whitelisted usage fields. Starting a fresh Claude session loads
the status-line setting. A missing field, unavailable subscription interface,
or unidentified duration does not turn into zero usage or trigger a
threshold. The supported actionable lengths are 300 minutes (`five_hour`)
and 10,080 minutes (`weekly`). Other lengths may appear in diagnostics.
Codex includes the provider's metered bucket. Claude's bucket is unknown.
Unidentified Codex accounts share one local fallback pool. Account identities
from Codex session metadata are hashed. Separate state directories for truly
separate installations do not share deduplication.

### Configuration example

Merge this optional top-level fragment with your existing Pushover and agent
configuration. Edit only the private configuration. Use stable, unique rule
IDs. Keep the executable and its directory under trusted ownership.

```json
{
  "usage": {
    "claude_pool": "personal",
    "commands": {
      "record-low-usage": {
        "argv": ["/home/YOUR_USER/bin/record-low-usage", "--source", "agent-notify"],
        "timeout_seconds": 15
      }
    },
    "rules": [
      {
        "id": "weekly-alert",
        "agent": "any",
        "window": "weekly",
        "remaining": [20, 10, 5],
        "actions": ["pushover"]
      },
      {
        "id": "codex-short-command",
        "agent": "codex",
        "window": "five_hour",
        "bucket": "codex",
        "remaining": [2],
        "actions": ["record-low-usage"]
      }
    ],
    "blocking": [
      {
        "id": "blocked-command",
        "agent": "any",
        "actions": ["record-low-usage"]
      }
    ]
  }
}
```

`agent` and `window` default to `any`. Omit `bucket` to include any
bucket, including unknown. Thresholds are distinct whole percentages
from 0 to 100 **remaining**. Rules can name one or more command IDs
and/or `pushover`. Blocking rules name commands, because the existing
`agents.<agent>.usage_limit` setting continues to control the original
blocking Pushover alert independently.

The first valid observation at or below a threshold triggers it. If an
observation crosses several thresholds, they are recorded separately and
combined into one notification or command per action name for that window.
Overlapping rules list their matches together when the same action is due.
Any-window rules evaluate each window separately. The same rule ID and
threshold fire once per agent, pool, bucket, window and period, even with
concurrent sessions or after restarting. Reset seconds within five seconds of the fixed period anchor are reconciled
as the same period. The anchor does not follow each incoming sample. Past
the anchor, a genuinely different deadline opens a new period. Before the
anchor, an early reset needs both a different deadline and a usage drop
greater than one percentage point. An already retired reset cannot reopen
its period. Older observations and expired snapshots do not trigger.
If a reset is missing, it does not open a new period. The first later known
reset attaches to that period without repeating alerts. If the source never
reports resets, deduplication stays in that period instead of guessing a
rollover. A provider reset without sufficient deadline and usage evidence
cannot be distinguished. Legacy scopes with nearby reset aliases reconcile
on first observation. The existing period and action history are preserved,
and the union of fired thresholds from the corresponding recent legacy
periods is carried forward to avoid replay. The old database did not record
a mapping from reset seconds to period numbers, so recovery is conservative. Blocking commands use the existing session and quota-window
scope, since a terminal error often has no bucket or account identity.

### Command execution and security

Commands receive one JSON object followed by a newline on stdin. Schema 1
includes `type` (`usage_threshold` or `usage_limit`), `agent`,
`source`, `observed_at` (Unix seconds), `reset_at` (Unix seconds or null),
and `matches` (rule IDs, with crossed `remaining` thresholds for threshold
events). Threshold events also include `pool`, `bucket`, `window`,
`duration_minutes`, `used_percent`, and `remaining_percent`. Blocking
events omit unavailable window and account fields. No transcripts, raw
account IDs, or credentials are included. The event is data and never
inserted into argv.

A short-lived worker runs each configured absolute executable directly with
its fixed argv, from `/`, as the existing unprivileged user. Its environment
contains only `PATH=/usr/bin:/bin`, the user's `HOME`, and `LANG=C.UTF-8`.
Stdout and stderr are discarded by default. Use trusted executables and inspect results
with `agent-notify usage`. Each config path has one serial command worker and
a separate serial Pushover worker. The configured timeout defaults to 30
seconds and can be 1–300 seconds. The worker cleans up the command process
group after exit or timeout. Trusted commands should remain in that group
and must not daemonize. There is no cooperative registration or execution
interface, and none of the usage worker commands are covered by cooperative
sandbox exemptions.

Queueing and threshold reservation are transactional in the private
`$XDG_STATE_HOME/agent-notify/usage/events.sqlite` database. Unclaimed jobs
can resume on the next watcher poll, configured Claude callback, or matching
blocking event. On recovery a previously claimed job becomes `unknown`
rather than running twice. Commands that start an external side effect
should implement their own idempotency if needed. A changed usage
configuration cancels pending jobs from the previous configuration when
claimed. The diagnostics show queue and claim timestamps, final outcomes,
and exit status when available. A hard worker kill outside systemd cannot
guarantee cleanup of an already detached command. Failed or unconfirmed
deliveries are not retried automatically.

Remove the `usage` rules to disable future actions. Remove the optional
Claude status-line command to stop its observations. To undo a runtime
upgrade, restore the installed runtime and metadata from the installer
snapshot, then restart the existing Codex user watcher. Preserve credentials
and automatic/cooperative databases. The usage database can remain in place
for a later reinstallation.

Sources: [Codex App Server rate limits](https://developers.openai.com/codex/app-server#rate-limits-chatgpt)
and [Claude status-line fields](https://code.claude.com/docs/en/statusline).

### Command failure alerts

Set these optional fields independently on any named entry in
`usage.commands`. The threshold or blocking rule needs to select the command
only. It does not need a `pushover` action for its command failures to alert.

```json
{
  "usage": {
    "commands": {
      "save-usage": {
        "argv": ["/home/YOUR_USER/bin/save-usage"],
        "timeout_seconds": 15,
        "notify_on_failure": true
      },
      "check-usage": {
        "argv": ["/home/YOUR_USER/bin/check-usage", "--quiet"],
        "timeout_seconds": 20,
        "notify_on_failure": true,
        "failure_output": "stderr",
        "failure_output_limit": 300
      }
    },
    "rules": [
      {
        "id": "check-weekly",
        "agent": "codex",
        "window": "weekly",
        "remaining": [10],
        "actions": ["save-usage", "check-usage"]
      }
    ]
  }
}
```

- `notify_on_failure` is a boolean and defaults to `false`.
- `failure_output` is `none` (default), `stderr`, `stdout`, or `both`.
- `failure_output_limit` is a shared output budget from 0 to 1,024 Unicode
  characters and defaults to 512. Zero omits output. The 1,024-character
  Pushover message limit can reduce this budget. The alert preserves the
  action, event, agent, available usage details, failure reason, and elapsed
  time before adding output. The included streams are labelled and omitted
  output is marked as truncated.

A nonzero exit, launch failure, timeout, or signal termination can alert.
Success is silent. An interrupted worker can leave an execution marked
`unknown`. This does not generate a failure alert because its actual
outcome is uncertain. The alert is queued once per finished execution on the
separate Pushover worker, independent of the event's other actions. A failed
or uncertain Pushover attempt generates no further action or automatic retry.

Only selected streams are captured. They are drained independently using fixed
size buffers, so verbose commands do not accumulate an unbounded transcript.
The command still receives the same minimal environment and normalized event.
Agent Notify does not attach credentials, environment variables, or session
records. It redacts exact occurrences of its configured Pushover keys from
the alert. **A script can still print other secrets, environment values, or
private files it reads itself.** Enable output inclusion only for scripts
whose output you have reviewed. Approved output is stored in the private queue
while its alert is pending and removed from the job on terminal delivery or
interrupted-delivery recovery. This is not a guarantee of secure erasure from
storage or backups.

### Optional active Codex allowance monitoring

The existing Codex watcher can read the authenticated account even while no
Codex sessions are open. Configure this in the private Agent Notify config
and continue to use the existing user watcher service:

```json
{
  "usage": {
    "passive": true,
    "active": {
      "mode": "when_rules",
      "interval_seconds": 120,
      "codex_path": "/home/YOUR_USER/.npm-global/bin/codex"
    }
  }
}
```

- `passive` defaults to `true`. Set it to `false` to stop evaluating
  rollout allowance snapshots. This does not disable terminal quota
  notifications or the Claude status-line adapter.
- `active.mode` defaults to `off`. `when_rules` polls only if there is a
  Codex or any-agent threshold rule. `always` continuously polls while the
  watcher is running, including without thresholds. A blocking-event-only
  rule does not require active reads.
- `interval_seconds` defaults to 120 and accepts 60–3,600. An unsuccessful
  read backs off, up to 900 seconds when the configured interval is shorter
  than that. It never retries faster than the configured interval.
- `codex_path` is an optional absolute executable path. Set it explicitly
  for a watcher whose service PATH differs from the interactive shell. The
  default checks PATH, then the user's `.local/bin` and `.npm-global/bin`.

The watcher makes one bounded read through a short-lived, dedicated stdio
App Server child and does not wait for it in the rollout scan. It uses the
watcher's Codex home, reads the account identity before and after the rate
limit call, and checks the response account against both. Matching account
and user IDs, bucket ID, and reported window duration map to the existing
passive threshold scope. A reply without verified identity is rejected.
While active mode is eligible, passive samples with an unidentified pool
or bucket remain visible but cannot independently trigger a threshold.
Legacy fallback firings cannot be attributed to a verified account.

The App Server returns rounded integer percentages and no backend
measurement timestamp. A query is stamped when the rate limit request
starts. Same-period Codex samples that regress beyond source precision are
ignored, and an overlapping rounded result does not overwrite a finer rollout
reading. Active samples can trigger only when the threshold is crossed even
allowing for half a percentage point of rounding. For example, an active
reading of 97% used can be displayed as 3% remaining but cannot by itself fire
a 3% rule. A precise rollout reading at the threshold can. Neither source
guarantees a warning before a fast usage jump.

```sh
~/.local/bin/agent-notify usage
~/.local/bin/agent-notify usage-refresh
```

`usage` is read-only and includes cached source and age, the reported and
canonical reset separately, period number, reconciliation counts, configured
polling eligibility, last successful read, last attempt, and recent failure
categories. `usage-refresh` performs one supported account read, prints
normalized measurements, and leaves the cache and actions untouched. It
works with polling off. Pass `--codex-home PATH` after `usage-refresh` when
needed. The automatic poller stores only named failure categories such as
`authentication_required`, `interface_unavailable`, `unverified_account`
and `timeout`. There are no login, reset-credit, thread, or model requests.

On Obtuse with Codex 0.174.0, two one-shot measurement samples initialized
in 0.19–0.24 s and answered the rate-limit RPC in 0.25–0.30 s. Each used
about 0.28 s of child CPU and about 106–110 MiB RSS while running. Total
elapsed including identity and shutdown checks was 0.95–1.07 s. A reused
child's three queries took 0.23–0.32 s each while holding about 112 MiB RSS.
The default favors releasing this memory between polls over saving the
small startup cost. These are local samples, not latency or usage guarantees.
