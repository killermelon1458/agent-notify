# Agent Notify development

## Boundaries

- Keep Pushover delivery, notification formatting, and deduplication shared. Keep Codex and Claude classification separate and unit-testable.
- Follow main-thread structured events. Use Codex native Stop and Claude’s explicit assignment completion signal. Accept account usage exhaustion only at terminal failure. Keep context limits, transient throttling, background work, progress, and child agents silent.
- Scope the installer to user-level files. Preserve unrelated settings, hook registrations, and hook trust. Keep the legacy migration opt-in and reversible. Never stop agent sessions.
- Use Python's standard library and ordinary Linux utilities. Avoid adding operational dependencies without a concrete portability requirement.

## Testing

- Run `python3 -m unittest discover -s tests -v` before installing a change. Test both accepted events and similar events that must stay silent.
- Use synthetic or redacted event shapes in tests. Use a temporary profile or mocked service manager for installer tests. Never deliberately exhaust real quotas, and label simulated and live verification separately.
- Verify install, reinstall, update, and removal when touching lifecycle code. Run `agent-notify doctor` after installation. Use the distinct test message for a live delivery check.

## Secrets and maintenance

- Keep tokens, personal configuration, backups, checkpoints, and logs outside Git. Do not print credential values or raw event payloads. Persist only hashed deduplication keys and expirations in the event database.
- Maintain compatibility with existing installations. When upstream changes an event format, inspect its authoritative documentation and representative local events, add a regression test, and document gaps in coverage.
- Document changed requirements or manual migration steps in the README. Keep local work state out of commits. Keep local commits scoped, and push or publish only with explicit authorization.
