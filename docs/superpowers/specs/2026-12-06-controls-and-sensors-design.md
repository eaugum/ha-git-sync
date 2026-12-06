# Git Sync v0.2.0: pause, controls and more sensors (design)

Status: approved by the owner on 2026-12-06. Builds on the v0.1.0 design
(`2026-12-05-ha-git-sync-design.md`), which stays the source of truth for
everything not changed here.

## Intent

The owner wants more control over Git Sync from Home Assistant itself: a
switch that pauses syncing, buttons for a manual sync and fetch, more
sensors that show what Git Sync is doing, and the two timing options as
entities instead of only in the options form.

## Goals

1. **Pause switch.** While paused, Git Sync makes no network calls: it
   pushes nothing to the remote and fetches nothing from it.
2. **Buttons:** "Sync now" and "Fetch now".
3. **More sensors** (listed below) and a **Problem** binary sensor.
4. **Timing as entities:** the push delay and the fetch interval as number
   entities.
5. **Fix:** `last_push` and `last_fetch` survive restarts, and the push
   made by the first sync in setup is shown.

## Non-goals

- No new behaviour for incoming changes. Install stays manual.
- The secret scan is not exposed as a switch: turning it off keeps its
  confirmation step in the options form.
- No per-direction pause (push only / fetch only).

## Anti-goals

- A pause that can leak: anything that reaches the remote, or fetches from
  it, while the switch is on.
- Losing the pause on an HA restart.
- Losing local edits made while paused.

## Decisions (owner-approved)

- **Pause means "do not touch git at all".** While paused, Git Sync makes
  no commit, no fetch, no push, no install, no conflict resolution and no
  restore. Edits accumulate on disk untouched (so terminal git use is
  free). The read-only state refresh still runs, so the sensors stay
  current.
- **No exceptions while paused.** The Sync now and Fetch now buttons, the
  `sync_now`, `fetch` and `restore_backup` actions, Install and the repair
  flows all refuse, with a message that Git Sync is paused.
- **Unpausing runs a sync immediately.** After that, everything is back to
  normal, and the fetch timer is re-armed.
- **The pause is persisted** across restarts.
- **The status sensor gets a new value, `paused`.** It wins over every
  other status.

## Entities

All are on the entry's existing service device.

| Platform | Key | Category | Value |
|---|---|---|---|
| switch | `paused` | config | pause on/off |
| button | `sync_now` | — | runs `async_sync_now` |
| button | `fetch_now` | — | runs `async_fetch` |
| sensor | `incoming_commits` | — | number of commits not yet installed (attribute `files`: up to 50 paths) |
| sensor | `pending_changes` | — | number of in-scope local paths changed since the last commit (attribute `files`: up to 50) |
| sensor | `conflicts` | — | number of conflicting files |
| sensor | `secret_findings` | — | number of suspected secrets blocking a commit |
| sensor | `next_push` | — | timestamp of the scheduled debounced push, or unknown |
| sensor | `last_error` | diagnostic | the current error text, or unknown |
| sensor | `local_commit` | diagnostic | short sha + subject of HEAD |
| sensor | `remote_commit` | diagnostic | short sha + subject of the fetched remote tip |
| binary_sensor | `problem` | — | on when the status is conflict, blocked_secret or error (device class `problem`) |
| number | `debounce` | config | push delay, seconds, 10–3600, step 10 |
| number | `fetch_interval` | config | fetch interval, seconds, 60–86400, step 60 |

## Approaches considered

1. **Pause as a gate in the coordinator, stored in an HA `Store`** (chosen).
   Every operation already goes through the coordinator (`_async_run` and
   the timers), so one gate covers the timers, the buttons, the actions,
   Install and the repairs. The `Store` pattern already exists for the
   secret allow list. Toggling takes effect at once.
2. **Pause as an entry option.** Rejected: options changes reload the
   entry, which is slow and restarts timers, and the switch would have to
   go through the options flow.
3. **Pause by stopping the timers only.** Rejected: the buttons, actions,
   Install and repairs would still reach the network, which breaks the
   anti-goal.

## Left to the builder

- Entity icons (in `icons.json`) and exact display names (in `strings.json`).
- How `pending_changes` is computed, as long as it reuses the existing
  status walk and stays cheap.
- The exact refusal text, as long as it says Git Sync is paused.
