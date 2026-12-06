# Git Sync v0.2.0: Pause, Controls and Sensors Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a persisted pause switch, Sync now and Fetch now buttons, eight new sensors, a Problem binary sensor, and number entities for the push delay and fetch interval. Also persist `last_push`/`last_fetch` across restarts.

**Architecture:** All state lives in the existing `GitSyncCoordinator` (`custom_components/git_sync/coordinator.py`). A new per-entry `Store` (`git_sync.state.<entry_id>`) holds `paused`, `last_push` and `last_fetch`. The pause is one gate inside the coordinator that every operation passes through. The new entity platforms are thin `CoordinatorEntity` classes on the existing service device (`update.device_info`).

**Tech Stack:** Python 3.14, Home Assistant custom integration (requires HA ≥ 2026.10.0), dulwich 1.2.22. Tests use pytest-homeassistant-custom-component 0.13.375 with local bare repos.

**Spec:** `docs/superpowers/specs/2026-12-06-controls-and-sensors-design.md`. The v0.1.0 spec `docs/superpowers/specs/2026-12-05-ha-git-sync-design.md` still applies to everything this plan doesn't change.

## Starting a new session: context

- **Repo:** `/Users/eivind.augum/Utvikling/ha-git-sync`, public on GitHub as `eaugum/ha-git-sync`, MIT licence. v0.1.0 is released from `main`.
- **Dev venv:** `.venv/` already exists. Run `.venv/bin/pytest`, `.venv/bin/ruff check .` and `.venv/bin/ruff format`.
- **Workflow:**
  - Make one branch per task, named `task/v2-NN-name`, and stack each new branch on the previous one.
  - Open a PR per task. CI must be green before merging: `tests` (pytest + ruff), `hassfest`, and `hacs`.
  - Merge with squash, then rebase the next branch onto `origin/main`.
- **Language and attribution:**
  - Talk to the owner in Norwegian. Write all code, comments, commits and PR text in English.
  - End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
  - End every PR body with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.
  - The repo's local git identity is `Eivind Augum <40201247+eaugum@users.noreply.github.com>`. Never use another email.
- **Safety:**
  - Never run tests against the owner's live Home Assistant or the private `eaugum/HA-backup` repo.
  - The owner runs v0.1.0 on that HA. Read-only checks through the home-assistant MCP are fine. Don't install or configure anything there unless the owner asks.
- **hassfest rules learned in CI:**
  - `strings.json` must contain no URLs.
  - `manifest.json` keys go domain, name, then alphabetical.
  - A fixable issue (one with a `fix_flow`) must not also have a top-level `description`.
  - `strings.json` and `translations/en.json` must be identical.
- **Test helpers:** `tests/conftest.py` provides these fixtures:
  - `config_dir` and `bare_remote`;
  - `setup_entry(prepare=None, **options)`, which seeds a repo and sets up an entry titled `remote`. Its entity ids look like `sensor.git_sync_remote_<key>`.
  - `tests/gitutil.py` has `make_remote_commit`, `remote_tip` and `remote_file`.

## Global Constraints

- **Pause:** while paused, Git Sync makes no git write and no network call (no commit, fetch, push, install, resolve or restore). The read-only state refresh keeps running.
- **No exceptions while paused:** the buttons, the actions (`sync_now`, `fetch`, `restore_backup`), Install, and the conflict, secret and restore repair flows all refuse with a translated message saying Git Sync is paused.
- **Unpausing** runs `async_sync_now()` at once and re-arms the fetch timer.
- **Persistence:** the pause, `last_push` and `last_fetch` are kept in the Store `git_sync.state.<entry_id>`, version 1, with data `{"paused": bool, "last_push": str | None, "last_fetch": str | None}`. Timestamps are ISO-8601 UTC.
- **Status:** the new value `Status.PAUSED = "paused"` takes priority over every other status.
- **Entities:** all share the existing device (`update.device_info(coordinator)`), use `_attr_has_entity_name = True`, `translation_key = key` and `unique_id = f"{entry_id}_{key}"`.
- **File lists in attributes** are capped at 50 paths.
- **Number ranges:**
  - `debounce`: 10–3600 s, step 10.
  - `fetch_interval`: 60–86400 s, step 60.
  - Both use `NumberMode.BOX` and `EntityCategory.CONFIG`.
- **Strings:** every new entity, state, exception and issue string goes in `strings.json` and `translations/en.json`, kept identical, with no URLs.
- **Never touch the token, the secret scan option, or `origin`.**

## Review Focus

1. **Pause during a running operation.** If the switch is turned on while a sync runs, that sync may finish. Nothing new may start after the switch is on, and that includes the debounce timer, the fallback scan, the fetch timer, and a retry queued by `_retry_sync`. Pinned in Task 2: `test_pause_cancels_scheduled_debounce_and_fetch`.
2. **Restart while paused.** After a reload the pause holds, and the first refresh makes no network call (`_async_first_refresh` normally syncs at once). Pinned in Task 2: `test_pause_survives_reload_and_first_refresh_is_quiet`.
3. **Unpause with edits made meanwhile.** Unpausing must commit and push them. Pinned in Task 2: `test_unpause_syncs_edits_made_while_paused`.
4. **Number entity changes take effect live, with no reload,** and survive a reload. Pinned in Task 5: `test_debounce_number_applies_live_and_persists`.
5. **A corrupt or missing state Store** must not block setup; fall back to the defaults. Pinned in Task 1: `test_state_store_missing_or_garbage_uses_defaults`.

---

### Task 1: Persisted coordinator state (last push/fetch, first-sync push)

**Files:**
- Modify: `custom_components/git_sync/coordinator.py`. Add a `state_store()` helper next to `allowlist_store()`, plus loading and saving.
- Modify: `custom_components/git_sync/__init__.py`. Await `coordinator.async_load_state()` in `async_setup_entry` before the platforms are forwarded. In `async_remove_entry`, also remove the state store.
- Modify: `custom_components/git_sync/config_flow.py`. In `async_step_confirm`, when `outcome.result` pushed something, add `data[CONF_FIRST_PUSH] = dt_util.utcnow().isoformat()` to the created entry.
- Modify: `custom_components/git_sync/const.py`. Add `CONF_FIRST_PUSH = "first_push"` and `STATE_STORE_VERSION = 1`.
- Test: `tests/test_coordinator_state.py` (new), `tests/test_config_flow.py`.

**Interfaces:**
- Produces:
  - `state_store(hass, entry_id) -> Store`, with key `f"git_sync.state.{entry_id}"`;
  - `GitSyncCoordinator.async_load_state() -> None`;
  - `GitSyncCoordinator._save_state() -> None`, a callback that uses `Store.async_delay_save(..., 1)`;
  - the attribute `GitSyncCoordinator._paused: bool`, loaded here and used by Task 2.
- `last_push` falls back to `entry.data[CONF_FIRST_PUSH]` when the store has none.

- [ ] **Step 1: Write the failing tests** in `tests/test_coordinator_state.py`:
  - `test_last_push_and_fetch_survive_reload`: push a local change (`async_sync_now`), then reload the entry with `hass.config_entries.async_reload`. Assert that `sensor.git_sync_remote_last_push` keeps the same value (not `unknown`), and the same for `last_fetch`.
  - `test_first_sync_push_is_shown`: set up an entry whose data contains `first_push: "2026-12-06T14:03:37+00:00"` and whose store is empty. Assert that the last-push sensor state is `2026-12-06T14:03:37+00:00`.
  - `test_state_store_missing_or_garbage_uses_defaults`: set `hass_storage["git_sync.state.<id>"] = {"version": 1, "data": "garbage"}`. Assert that setup succeeds, `coordinator._paused is False`, and last push is unknown.
  - `test_remove_entry_deletes_state_store`: after `async_remove`, the key `git_sync.state.<id>` is gone from `hass_storage`.
  - In `tests/test_config_flow.py`, `test_first_sync_records_first_push`: after a first sync that pushes, `entry.data["first_push"]` is set. When nothing was pushed (the remote is already the same), the key is absent.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_coordinator_state.py tests/test_config_flow.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.**
  - `_save_state` is called wherever `_last_push` or `_last_fetch` is set (`_record_push`, `_network_op_done`) and, later, `_paused`.
  - Parse the stored ISO strings with `dt_util.parse_datetime`. Anything else (wrong type, unparsable) counts as missing.
- [ ] **Step 4: Run** `.venv/bin/pytest -q && .venv/bin/ruff check .`. Expected: everything passes, with no warnings.
- [ ] **Step 5: Commit** `feat: persist last push/fetch and show the first-sync push`.

### Task 2: Pause gate, `paused` status and the pause switch

**Files:**
- Modify: `custom_components/git_sync/const.py`. Add `Status.PAUSED = "paused"` as the last enum member.
- Modify: `custom_components/git_sync/errors.py`. Add `class Paused(GitSyncError)` with the default message `"Git Sync is paused"`.
- Modify: `custom_components/git_sync/coordinator.py`. Add the gate, `async_set_paused` and the status priority.
- Create: `custom_components/git_sync/switch.py`.
- Modify: `custom_components/git_sync/__init__.py`. Set `PLATFORMS` to `[Platform.BINARY_SENSOR, Platform.BUTTON, Platform.NUMBER, Platform.SENSOR, Platform.SWITCH, Platform.UPDATE]`, adding each platform in the task that creates its file. This task adds SWITCH.
- Modify: `custom_components/git_sync/services.py`, `update.py` and `repairs.py`. Surface the `Paused` refusal.
- Modify: `strings.json` and `translations/en.json`:
  - `entity.switch.paused`;
  - `entity.sensor.status.state.paused`;
  - `exceptions.paused`;
  - an abort reason `paused` for each repair flow.
- Test: `tests/test_pause.py` (new). Extend `tests/test_sensor.py` for the new status option.

**Interfaces:**
- Consumes: `_paused` and `_save_state()` from Task 1.
- Produces:
  - `GitSyncCoordinator.paused -> bool`, a property;
  - `async GitSyncCoordinator.async_set_paused(paused: bool) -> None`;
  - `errors.Paused`;
  - `Status.PAUSED`.
- Gate semantics:
  - `async_sync_now()` and `async_fetch()` return `"Git Sync is paused"` and do nothing.
  - `async_install()`, `async_resolve()`, `async_restore_backup()` and `async_allow()` raise `Paused`.
  - The timers' callbacks return early.
  - The `_async_first_refresh` sync and the arming of the fetch timer are skipped while paused.

- [ ] **Step 1: Write the failing tests** in `tests/test_pause.py`:
  - `test_paused_makes_no_network_calls`: turn `switch.git_sync_remote_paused` on, edit a file, then fire the poll and debounce time (`async_fire_time_changed`) and call the `sync_now` and `fetch` actions. Assert:
    - `remote_tip(bare_remote, BRANCH)` is unchanged;
    - the HEAD commit is unchanged (nothing was committed);
    - the actions raise `HomeAssistantError` with translation key `paused`;
    - `sensor.git_sync_remote_status` is `paused`.
  - `test_pause_cancels_scheduled_debounce_and_fetch`: edit a file so a debounced sync is scheduled, then turn pause on and advance time past the debounce and the fetch interval. Assert that no push happened and no fetch ran (`last_fetch` is unchanged).
  - `test_pause_survives_reload_and_first_refresh_is_quiet`: pause, make a remote commit, then reload. Assert that the switch is still on, `refs/git_sync/remote/main` is unchanged (nothing was fetched), and the status is `paused`.
  - `test_unpause_syncs_edits_made_while_paused`: pause, edit a file, then unpause. Assert that the remote file has the edit and the status is `in_sync`.
  - `test_install_and_repairs_refuse_while_paused`:
    - Pressing install on `update.git_sync_remote` raises `HomeAssistantError` with translation key `paused`.
    - A conflict fix flow aborts with reason `paused`. Reuse the conflict setup from `tests/test_repairs_conflict.py`.
    - The `restore_backup` action raises with translation key `paused`.
  - `test_running_sync_finishes_but_nothing_new_starts`: patch `SyncEngine.outgoing_sync` to block on a `threading.Event`, start a sync, turn pause on, then release the event. Assert that the push completed and that a second queued sync (`_retry_sync`) did not run.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_pause.py -q`. Expected: FAIL (there is no switch entity yet).
- [ ] **Step 3: Implement the gate.**
  - Put a check at the top of `_async_run`, inside the lock, so a call queued before the pause is also refused. It sets `_run_error = "Git Sync is paused"`, or raises `Paused` when `reraise`.
  - Put early returns in `_poll_due`, `_scan_due`, `_debounce_due`, `_fetch_due` and `_async_first_refresh`.
  - `async_set_paused(True)` cancels `_debounce_unsub` and `_fetch_unsub`, clears `_retry_sync`, saves, and refreshes.
  - `async_set_paused(False)` saves, runs `async_sync_now()`, then calls `_arm_fetch()`.
  - In `_async_compute_data`, check `self._paused` first and return `Status.PAUSED`.
- [ ] **Step 4: Implement `switch.py`:** `GitSyncPauseSwitch(CoordinatorEntity, SwitchEntity)` with key `paused`, `EntityCategory.CONFIG`, `is_on = coordinator.paused`, and turn on/off calling `async_set_paused`.
- [ ] **Step 5: Map the refusals.**
  - `services.py`: when the reason is the paused message, or the error is `Paused`, raise `HomeAssistantError(translation_domain=DOMAIN, translation_key="paused")`.
  - `update.py` `async_install`: map `Paused` to the same error.
  - `repairs.py`: each flow's first step aborts with `reason="paused"` when `coordinator.paused`.
- [ ] **Step 6: Run** `.venv/bin/pytest -q && .venv/bin/ruff check .`. Expected: everything passes. The existing status-enum test now includes `paused`.
- [ ] **Step 7: Commit** `feat: pause switch that stops all syncing`.

### Task 3: Sync now and Fetch now buttons

**Files:**
- Create: `custom_components/git_sync/button.py`.
- Modify: `__init__.py` (add `Platform.BUTTON`), `strings.json` and `translations/en.json` (`entity.button.sync_now`, `entity.button.fetch_now`), and `icons.json` (`mdi:source-branch-sync`, `mdi:download`).
- Test: `tests/test_button.py` (new).

**Interfaces:**
- Consumes: `async_sync_now() -> str | None`, `async_fetch() -> str | None`, and `paused` from Task 2.
- Produces: `button.git_sync_remote_sync_now` and `button.git_sync_remote_fetch_now`.

- [ ] **Step 1: Write the failing tests:**
  - `test_sync_now_button_pushes`: edit a file, press `button.git_sync_remote_sync_now` (`button.press`). Assert that the remote has the edit.
  - `test_fetch_now_button_updates_update_entity`: make a remote commit, press `button.git_sync_remote_fetch_now`. Assert that `update.git_sync_remote` is `on`.
  - `test_button_failure_raises`: patch `SyncEngine.outgoing_sync` to raise `RemoteUnreachable("down")`. Pressing the button raises `HomeAssistantError` whose message contains `down`.
  - `test_buttons_refuse_while_paused`: the press raises `HomeAssistantError` with translation key `paused`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_button.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** one `GitSyncButton` class driven by a description tuple holding `press_fn: Callable[[GitSyncCoordinator], Awaitable[str | None]]`. A non-None result is raised with the same translation keys the services use (`sync_failed`, `fetch_failed`, `paused`); reuse the services' error helper rather than duplicating it.
- [ ] **Step 4: Run** `.venv/bin/pytest -q && .venv/bin/ruff check .`. Expected: everything passes.
- [ ] **Step 5: Commit** `feat: sync now and fetch now buttons`.

### Task 4: New sensors and the Problem binary sensor

**Files:**
- Modify: `custom_components/git_sync/coordinator.py`.
  - Add the fields `pending: tuple[str, ...] = ()`, `next_push: datetime | None = None`, `local_commit: str | None = None` and `remote_commit: str | None = None` to `GitSyncData`.
  - In `_read_state`, compute `pending` from `self._engine.repo.status(scope).changed`, using the engine's scope and the same filtering the outgoing sync uses.
  - Compute the commit summaries (short sha + subject) in `_read_state`.
  - Record `next_push` when `_schedule_debounced_sync` arms the timer, and clear it when the timer fires or is cancelled.
- Modify: `custom_components/git_sync/sensor.py`. Add descriptions and an `attr_fn` for the `files` attribute.
- Create: `custom_components/git_sync/binary_sensor.py`.
- Modify: `__init__.py` (add `Platform.BINARY_SENSOR`), `strings.json`, `translations/en.json` and `icons.json`.
- Test: extend `tests/test_sensor.py`; add `tests/test_binary_sensor.py` (new).

**Interfaces:**
- Consumes: `GitSyncData` from earlier tasks. `incoming.commits` and `incoming.files[*].path` come from `engine.Incoming`.
- Produces the sensor keys `incoming_commits`, `pending_changes`, `conflicts`, `secret_findings`, `next_push`, `last_error`, `local_commit` and `remote_commit`, and the binary sensor key `problem`.
- Categories: `last_error`, `local_commit` and `remote_commit` are `EntityCategory.DIAGNOSTIC`.
- Device classes: `next_push` uses `SensorDeviceClass.TIMESTAMP`. The four count sensors use `state_class=SensorStateClass.MEASUREMENT` and no unit.

- [ ] **Step 1: Write the failing tests:**
  - `test_new_sensors_created_with_ids`: all eight `sensor.git_sync_remote_<key>` and `binary_sensor.git_sync_remote_problem` exist on the update entity's device. Their unique ids are `f"{entry_id}_{key}"`.
  - `test_incoming_commits_and_files`: two remote commits that change `a.yaml` and `b.yaml`, followed by a fetch. Assert that `incoming_commits` is `2` and its `files` attribute is `["a.yaml", "b.yaml"]`.
  - `test_pending_changes_counts_unsynced_edits`: use `setup_entry(debounce=3600)`, edit `a.yaml`, and refresh. Assert `pending_changes` is `1` with `files == ["a.yaml"]`. After `async_sync_now`, it is `0`.
  - `test_pending_files_attribute_capped_at_50`: create 60 new yaml files. Assert the state is `60` and the attribute has length `50`.
  - `test_next_push_set_while_debounce_pending`: after an edit and a poll tick, `next_push` is a timestamp about 60 s ahead. After the debounce fires, it is `unknown`.
  - `test_problem_binary_sensor`:
    - off when in sync;
    - on with a conflict (reuse the fixture from `test_repairs_conflict.py`);
    - on with `RemoteUnreachable`;
    - off when paused, because paused is not a problem.
  - `test_commit_summary_sensors`: `local_commit` starts with the first 7 characters of HEAD's sha, followed by a space and the subject.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_sensor.py tests/test_binary_sensor.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** `problem` is on exactly when `data.status` is one of `CONFLICT`, `BLOCKED_SECRET` or `ERROR`. Add an `attr_fn: Callable[[GitSyncData], dict[str, Any]] | None = None` to `GitSyncSensorDescription`.
- [ ] **Step 4: Run** `.venv/bin/pytest -q && .venv/bin/ruff check .`. Expected: everything passes.
- [ ] **Step 5: Commit** `feat: sensors for incoming, pending, conflicts, findings and a problem binary sensor`.

### Task 5: Push delay and fetch interval as number entities

**Files:**
- Create: `custom_components/git_sync/number.py`.
- Modify: `custom_components/git_sync/coordinator.py`. Add `async_set_debounce(seconds: int) -> None` and `async_set_fetch_interval(seconds: int) -> None`. They apply the new value live by re-arming a pending debounce or fetch timer with the new delay.
- Modify: `__init__.py` (add `Platform.NUMBER`), `strings.json`, `translations/en.json` and `icons.json`.
- Test: `tests/test_number.py` (new).

**Interfaces:**
- Consumes: `CONF_DEBOUNCE` and `CONF_FETCH_INTERVAL` from `const.py`, and the coordinator's `_debounce`, `_fetch_interval` and `_fetch_delay`.
- Produces: `number.git_sync_remote_debounce` and `number.git_sync_remote_fetch_interval`.
- Persistence:
  - Write the new value with `hass.config_entries.async_update_entry(entry, options={**entry.options, key: value})`.
  - The options flow is an `OptionsFlowWithReload`, which reloads only when the flow itself completes. There is no update listener, so this write doesn't reload. Verify that, and don't add a listener.

- [ ] **Step 1: Write the failing tests:**
  - `test_debounce_number_applies_live_and_persists`:
    - Set `number.git_sync_remote_debounce` to `120` (`number.set_value`).
    - Assert `entry.options["debounce"] == 120` and that the entry was not reloaded: the coordinator object `is` the same one.
    - Edit a file and fire time at +60 s: nothing is pushed. At +120 s, it is pushed.
    - After a reload, the number shows `120`.
  - `test_fetch_interval_number_applies_live`: set it to `60`, make a remote commit, and fire time at +60 s. Assert the update entity is `on`.
  - `test_number_ranges`: the attributes have `min`, `max` and `step` of 10/3600/10 for debounce and 60/86400/60 for the fetch interval.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_number.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** one `GitSyncNumber` class driven by descriptions holding `option_key` and `apply_fn`.
- [ ] **Step 4: Run** `.venv/bin/pytest -q && .venv/bin/ruff check .`. Expected: everything passes.
- [ ] **Step 5: Commit** `feat: push delay and fetch interval as number entities`.

### Task 6: Docs, diagnostics and release v0.2.0

**Files:**
- Modify: `README.md`. Under "Entities, actions and events", add the pause switch (what it stops and what happens on unpause), the buttons, the sensors, the binary sensor and the numbers. Add `paused` to the status values. Add an example automation that sends a notification when `binary_sensor.<...>_problem` turns on.
- Modify: `custom_components/git_sync/diagnostics.py`. Add `paused` and the counts of `pending` and incoming.
- Test: extend `tests/test_diagnostics.py` (`paused` is present, and the token is still absent).

- [ ] **Step 1: Write the failing diagnostics test** `test_diagnostics_include_paused`.
- [ ] **Step 2: Implement it, and update the README.**
- [ ] **Step 3: Run** `.venv/bin/pytest -q && .venv/bin/ruff check .`. Expected: everything passes.
- [ ] **Step 4: Commit** `docs: document pause, buttons, sensors and numbers`. Open the PR and merge when green.
- [ ] **Step 5 (controller):** after a final whole-branch review on the most capable model, create the GitHub release `v0.2.0` from `main` with `gh release create v0.2.0 --target main`, and with notes listing the new entities. The release workflow sets the manifest version and uploads `git_sync.zip`. Verify that the asset exists and that its `manifest.json` has `"version": "0.2.0"`.
