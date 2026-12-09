# Adaptive Codex allowance monitoring plan

## Background and objective

Agent Notify supports passive Codex allowance monitoring and optional active reads through the Codex App Server `account/rateLimits/read` interface. The existing active modes are `off`, `when_rules`, and `always`.

Agent Auto Stop completed its first natural production crossing at 3% weekly remaining. Codex received the checkpoint instruction during active development, reported saving a recovery checkpoint, and stopped while still displaying 3% remaining. The operator approved lowering the future deployed threshold to **2% weekly remaining** to maximize usable allowance. This plan records that decision. The deployed configuration was left unchanged.

Add an optional adaptive hybrid mode that uses passive observations while they are sufficient and makes direct reads when timely threshold detection needs fresher data. Preserve the existing modes and backward compatibility.

## Preliminary Codex findings

Codex 0.174.0 reportedly issues native warnings at 50%, 25%, 10%, and 5% remaining, subject to applicable filtering. Preliminary external source inspection also reported these internal polling intervals:

| Remaining allowance | Reported interval |
| --- | --- |
| Above 25% | 60 seconds |
| Between 10% and 25% | 30 seconds |
| Between 1% and 10% | 15 seconds |
| At or below 1% | 5 seconds |

The Agent Notify implementation agent has yet to verify these findings independently. Confirm the exact boundaries and filtering during future discovery. [Versioned Codex 0.174.0 source](https://github.com/openai/codex/tree/rust-v0.174.0)

## Discovery before implementation

- Determine whether Codex persists its native background allowance observations in structured session records accessible to Agent Notify and whether the current passive monitor already captures them.
- Determine whether native warnings correspond to predictable, externally observable numerical readings. Prefer structured numerical observations over terminal warning text.
- Check whether usable observations continue while Codex is idle, during active assignments, and during long-running tool calls.
- Evaluate whether the existing active monitoring infrastructure can support adaptive behavior with limited architectural changes.

## Proposed behavior

- Rely on passive observations when remaining allowance is comfortably above every applicable unfired threshold.
- Start direct polling as remaining allowance approaches an applicable threshold. Suppress redundant reads while sufficiently fresh passive observations are available.
- Refresh actively at a fallback interval when passive data becomes stale, including when no local Codex sessions are active.
- Suspend unnecessary active polling once all applicable thresholds have fired for the period. Reevaluate monitoring needs after a reset or configuration change.
- Make the activation margin, passive freshness requirement, stale-data fallback interval, and near-threshold polling interval configurable.

For the future Agent Auto Stop rule at 2% weekly remaining, **5% remaining** as the active-monitoring entry point and a **15-second target observation interval** are candidates for qualification.

Evaluate each allowance window independently. A depleted five-hour window should leave an unrelated weekly rule's polling decision unchanged. A query initiated for either window can update both when the response contains both. Support multiple thresholds and preserve account identity, reset reconciliation, observation ordering, rounding safeguards, and duplicate suppression across active and passive observations.

## Reliability

Active monitoring can improve observation frequency. Its numerical precision can still be limited by rounding. Delayed observations, rapid consumption, and concurrent usage across machines can cause readings to jump past a threshold. Codex's native warning levels do not guarantee timely observations. Favor reliable detection when freshness and query reduction conflict.

## Future qualification

Use synthetic observations wherever practical. Label simulated and live evidence separately, and never deliberately consume model allowance to force a live crossing. Verify:

- Passive-only behavior when safely distant from a threshold, activation near a threshold, and suppression of redundant queries.
- Stale-data recovery, including with no local sessions, and jumps across thresholds.
- Mixed active and passive observations, multiple rules and windows, watcher restarts, allowance resets, and configuration changes.
- Concurrent or remote account usage, failure handling, and resource consumption.
- Compatibility with Agent Auto Stop, including preservation of threshold and deduplication semantics.

## Project ownership

Implement adaptive allowance monitoring in Agent Notify. Agent Timer and Agent Auto Stop remain independent. Their respective implementation agents own any required changes to those projects.
