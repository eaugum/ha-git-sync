# Git Sync Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A HACS custom integration `git_sync` that commits and pushes in-scope `/config` changes automatically, and brings remote commits in only when the user presses Install on an Update entity. Conflicts are resolved per file in a Repair flow.

**Architecture:** A pure-Python, HA-free sync engine (`engine.py`, built from `scope`, `secret_scan`, `gitrepo`, `remote`, `merge` and `backups`) does all git and filesystem work synchronously and is unit-tested against local bare repositories. A `DataUpdateCoordinator` runs the engine in the executor with timeouts, polls the in-scope files for changes, debounces them, and exposes the results to the Update entity, the sensors, the Repairs, the services and the diagnostics.

**Tech Stack:** Python 3.14, Home Assistant custom integration, dulwich 1.2.22 (pure-Python git, no `git` binary), pytest + pytest-homeassistant-custom-component 0.13.375 (HA 2026.10.4), ruff, GitHub Actions (pytest, hassfest, HACS action).

**Spec:** `docs/superpowers/specs/2026-12-05-ha-git-sync-design.md`. Executors read both documents. The design is approved and must not be reopened.

## Global Constraints

- Domain `git_sync`, display name "Git Sync", repo `eaugum/ha-git-sync`, MIT license.
- All code, comments, docs, commit messages, issues and PR text are in English.
- `manifest.json` `requirements`: `["dulwich==1.2.22", "merge3==1.0.0"]` (merge3 is dulwich's `merge` extra, required by its text merge). No external `git` binary, in code or in tests (tests build their commits with dulwich).
- Every git and filesystem call runs in the executor (`hass.async_add_executor_job`). The event loop never does file I/O or network I/O.
- Network operations use `dulwich.client.get_transport_and_path(..., timeout=NETWORK_TIMEOUT)`, with `NETWORK_TIMEOUT = 30` seconds. Each engine call from the coordinator is wrapped in `asyncio.timeout(CYCLE_TIMEOUT)`, with `CYCLE_TIMEOUT = 300`.
- Hard deny list, verbatim and not configurable: `secrets.yaml`, `**/secrets.yaml`, `.storage/**`, `.cloud/**`, `.git/**`, `*.db`, `*.db-*`, `*.log*`, `*.key`, `*.pem`, `id_*`, `.ssh/**`, `ssh/**`, `zigbee2mqtt/**`, `deps/**`, `tts/**`, `.cache/**`, `custom_components/**`, `.HA_VERSION`, `.git_sync/**`.
- Default include: `*.yaml`, `packages/**`, `themes/**`, `blueprints/**`, `esphome/*.yaml`.
- Defaults: push debounce 60 s, fallback scan 5 min, fetch interval 10 min, secret scan on, branch `main`, backups kept for the last 10 installs.
- Git Sync never force-pushes, never switches branches, never rewrites the user's `origin`, and never writes to `/config` outside Install, Restore, or the confirmed first-sync setup (which writes nothing to the working tree).
- Its own refs live under `refs/git_sync/`: `refs/git_sync/remote/<branch>` (last fetched remote tip), `refs/git_sync/merged` (last pushed merge commit), and `refs/git_sync/pre-adopt` (the old local HEAD kept when first sync re-points the branch).
- Status enum (`sensor.git_sync_<repo>_status`): `in_sync`, `pushing`, `incoming`, `conflict`, `blocked_secret`, `error`.
- Events: `git_sync_pushed` `{entry_id, sha, files}` and `git_sync_installed` `{entry_id, old_sha, new_sha, files}`.
- Services: `git_sync.sync_now`, `git_sync.fetch`, `git_sync.restore_backup`.
- Never log or expose the token. Diagnostics redact `token` and `username`.
- Tests never touch a live Home Assistant or `eaugum/HA-backup`. Remotes in tests are local bare repositories under `tmp_path`.
- Workflow: one feature branch per task (`task/NN-short-name`), one PR per task, squash merge only once CI is green. Every task is TDD: the test fails first, then passes.

## Path and glob semantics (decided here, used by Tasks 2–17)

- Paths are POSIX strings relative to the repo root (`/config`), for example `packages/lights.yaml`.
- Include and exclude globs are anchored at the root: `*` never crosses `/`, and `**` matches any number of path segments. Matching uses `re.fullmatch(glob.translate(p, recursive=True, include_hidden=True), path)`. `*.yaml` therefore matches only root-level YAML files.
- Deny patterns match the full path **or any tail of the path that starts at a segment boundary**. `secrets.yaml` therefore denies `packages/secrets.yaml`, `.git/**` denies `esphome/.git/HEAD`, and `id_*` denies `foo/id_rsa`. The deny list errs on the side of blocking.
- Symlinks are never followed, committed or written. Directories that contain a `.git` entry (nested repositories) are scanned for in-scope files, but their `.git` is never entered. A gitlink (submodule) entry in a tree is treated as out of scope: it is left untouched, and so is everything under its path.
- File content is byte-exact. There is no CRLF conversion. New files get mode `0o100644`. Changed files keep the mode their entry has in the parent tree.

## Review Focus

1. **Nested repo inside an include glob.** The author's `esphome/` has its own `.git`. The scan must never enter `esphome/.git/**`, and a gitlink at `esphome` must stay untouched. Tested in Task 2 (`test_iter_files_skips_nested_git_dir`) and Task 5 (`test_commit_leaves_gitlink_untouched`).
2. **Binary or non-UTF-8 files in scope** (images under `themes/**`). The secret scan must not crash, and the release notes show such files as "binary" instead of line counts. Tested in Task 3 (`test_scan_binary_file_does_not_crash`) and Task 9 (`test_incoming_marks_binary_files`).
3. **Crash between writing files and moving HEAD during Install.** The next outgoing sync sees the written files as HA changes. They are identical to the remote's, so the merge is clean and no work is lost. Tested in Task 10 (`test_interrupted_install_recovers_cleanly`).
4. **Remote history rewritten (force-pushed) or a protected branch.** A push is rejected, Git Sync never force-pushes, the status becomes `error` and a Repair issue is raised. Tested in Task 6 (`test_push_non_fast_forward_raises`) and Task 12 (`test_push_rejected_raises_issue`).
5. **Delete on one side, modify on the other.** It must surface as a conflict, and "Keep Home Assistant version" must produce a deletion, not an empty file. Tested in Task 7 (`test_delete_modify_conflict_resolves_to_deletion`).

---

## File structure

```
custom_components/git_sync/
  __init__.py        setup/unload entry, register services, forward platforms
  manifest.json      domain, requirements, config_flow, iot_class cloud_polling
  const.py           DOMAIN, defaults, Status enum, keys, timeouts, ALLOWED_URL_SCHEMES
  errors.py          GitSyncError hierarchy
  scope.py           include/exclude/.gitignore/deny matching + in-scope file walk
  secret_scan.py     token-format and literal-key detection
  gitrepo.py         LocalRepo: open/init, branch state, index lock, status, commit
  remote.py          ls_remote / fetch / push with explicit credentials
  merge.py           ancestry relation, in-memory three-way merge, resolutions, conflict diff
  backups.py         create / prune / list / restore install backups
  engine.py          SyncEngine: outgoing sync, incoming, install, first sync, conflict resolution
  coordinator.py     GitSyncCoordinator: change polling, debounce, intervals, status, events, issues
  config_flow.py     config flow (remote → local repo → scope/author → confirm) + options flow
  update.py          Update entity
  sensor.py          last_push, last_fetch, status
  repairs.py         conflict flow, secret flow, restore flow
  services.py        sync_now, fetch, restore_backup
  diagnostics.py     redacted diagnostics
  services.yaml, strings.json, translations/en.json
tests/
  conftest.py        fixtures: bare remote, config dir, entry factory
  gitutil.py         dulwich-only helpers: make_remote_commit, read_remote_file, remote_tip
  test_*.py          one per module
hacs.json, pyproject.toml, requirements_test.txt, README.md, LICENSE
.github/workflows/tests.yml, validate.yml, release.yml
```

---

### Task 1: Repository scaffolding and CI

**Files:**
- Create: `custom_components/git_sync/__init__.py`, `manifest.json`, `const.py`, `config_flow.py` (stub), `strings.json`, `translations/en.json`
- Create: `hacs.json`, `pyproject.toml`, `requirements_test.txt`, `.gitignore` (include `.superpowers/`), `README.md` (a short stub — the HACS action fails without one; Task 18 writes the full README)
- Create: `.github/workflows/tests.yml`, `.github/workflows/validate.yml`
- Test: `tests/conftest.py`, `tests/test_init.py`

**Interfaces:**
- Produces: `const.DOMAIN = "git_sync"`; `const.Status(StrEnum)` with the six values above; constants `DEFAULT_INCLUDE`, `DEFAULT_DEBOUNCE = 60`, `DEFAULT_SCAN_INTERVAL = 300`, `DEFAULT_FETCH_INTERVAL = 600`, `BACKUPS_KEPT = 10`, `NETWORK_TIMEOUT = 30`, `CYCLE_TIMEOUT = 300`, `CHANGE_POLL_SECONDS = 15`, `ALLOWED_URL_SCHEMES = ("https",)`; config keys `CONF_URL, CONF_BRANCH, CONF_USERNAME, CONF_TOKEN, CONF_INCLUDE, CONF_EXCLUDE, CONF_AUTHOR_NAME, CONF_AUTHOR_EMAIL, CONF_DEBOUNCE, CONF_SCAN_INTERVAL, CONF_FETCH_INTERVAL, CONF_SECRET_SCAN`.
- `tests/conftest.py` fixture `auto_enable_custom_integrations` (autouse, wraps `enable_custom_integrations`).

- [ ] **Step 1: Write the failing test** `tests/test_init.py::test_manifest_loads`

```python
async def test_manifest_loads(hass):
    integration = await async_get_integration(hass, "git_sync")
    assert integration.domain == "git_sync"
    assert integration.requirements == ["dulwich==1.2.22"]
    assert integration.config_flow is True
```

- [ ] **Step 2: Run** `pytest tests/test_init.py -v`. Expected: FAIL (integration not found).
- [ ] **Step 3: Create the scaffolding.**
  - `manifest.json`: `domain`, `name: "Git Sync"`, `codeowners: ["@eaugum"]`, `config_flow: true`, `documentation`/`issue_tracker` pointing at the GitHub repo, `iot_class: "cloud_polling"`, `integration_type: "service"`, `requirements: ["dulwich==1.2.22"]`, `version: "0.1.0"`.
  - `hacs.json`: `{"name": "Git Sync", "homeassistant": "2026.10.0", "render_readme": true}`.
  - `config_flow.py`: `GitSyncConfigFlow(ConfigFlow, domain=DOMAIN)` with `VERSION = 1` and no steps yet.
  - `__init__.py`: `async_setup_entry` returns `True`, and `async_unload_entry` returns `True`.
  - `pyproject.toml`: pytest `asyncio_mode = "auto"`, `testpaths = ["tests"]`, ruff with target `py314`. `requirements_test.txt`: `pytest-homeassistant-custom-component==0.13.375`, `dulwich==1.2.22`.
- [ ] **Step 4: Run** `pytest tests -v` and `ruff check .`. Expected: PASS.
- [ ] **Step 5: CI workflows.**
  - `tests.yml`: Python 3.14, install `requirements_test.txt`, run `ruff check .` and `pytest`, on push and on PR.
  - `validate.yml`: `home-assistant/actions/hassfest@master`, plus `hacs/action@main` with `category: integration` and `ignore: brands`. Brand submission is a later follow-up, noted in the README.
- [ ] **Step 6: Commit** `chore: scaffold git_sync integration with CI`, open a PR, confirm that all three checks are green, then merge.

---

### Task 2: Scope and the hard deny list

**Files:**
- Create: `custom_components/git_sync/scope.py`
- Test: `tests/test_scope.py`

**Interfaces:**
- Produces:
  - `DENY_PATTERNS: tuple[str, ...]` (the verbatim list).
  - `is_denied(path: str) -> bool`.
  - `class Scope(include: Sequence[str], exclude: Sequence[str], ignored: Callable[[str], bool] | None = None)` with `matches(path: str) -> bool` (include and not exclude and not ignored and not denied), and `iter_files(root: Path) -> Iterator[str]` (sorted, in-scope regular files only).
  - `Scope.for_repo(root: Path, include, exclude) -> Scope`. It wires `.gitignore` through `dulwich.ignore.IgnoreFilterManager.from_repo(repo).is_ignored(path)`.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("path", ["secrets.yaml", "packages/secrets.yaml", ".storage/core.config",
    "home-assistant_v2.db", "home-assistant_v2.db-wal", "home-assistant.log.1", "esphome/.git/HEAD",
    "custom_components/x/__init__.py", ".HA_VERSION", ".git_sync/backups/a/x.yaml", "foo/id_rsa", "x.pem"])
def test_denied(path): assert is_denied(path)

def test_default_include_is_root_anchored():
    s = Scope(DEFAULT_INCLUDE, [])
    assert s.matches("automations.yaml") and s.matches("packages/a/b.yaml") and s.matches("esphome/node.yaml")
    assert not s.matches("www/x.yaml") and not s.matches("esphome/sub/x.yaml")

def test_deny_beats_include(): assert not Scope(["**"], []).matches("secrets.yaml")
def test_exclude_beats_include(): assert not Scope(["packages/**"], ["packages/old/**"]).matches("packages/old/a.yaml")
def test_gitignore_respected(tmp_path): ...  # repo with .gitignore "packages/private.yaml" → not matched
def test_iter_files_walks_only_in_scope_dirs(tmp_path, monkeypatch):
    # create www/big/... and .storage/...; spy on os.scandir and assert neither directory is ever scanned
def test_iter_files_skips_nested_git_dir(tmp_path):
    # esphome/.git/config + esphome/node.yaml → yields "esphome/node.yaml", never scans esphome/.git
def test_iter_files_skips_symlinks(tmp_path): ...  # symlinked x.yaml is not yielded
```

- [ ] **Step 2: Run** `pytest tests/test_scope.py -v`. Expected: FAIL (ImportError).
- [ ] **Step 3: Implement `scope.py`.** `iter_files` computes each include glob's static prefix (the segments before the first one containing `*?[`), walks only from those prefixes with `os.scandir`, recurses only when the glob contains `**` or has more segments, prunes denied and excluded directories before descending, and dedupes the results.
- [ ] **Step 4: Run** `pytest tests/test_scope.py -v`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(scope): include/exclude/gitignore matching with hard deny list`.

---

### Task 3: Secret scan

**Files:**
- Create: `custom_components/git_sync/secret_scan.py`
- Test: `tests/test_secret_scan.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) SecretFinding(path: str, line: int, kind: str, masked: str, line_hash: str)`. `kind` is one of `github_token`, `gitlab_token`, `aws_key`, `slack_token`, `private_key`, `jwt`, `literal_secret`. `line_hash` is the sha256 hex of the stripped line.
  - `scan_file(path: str, data: bytes) -> list[SecretFinding]`.
  - `filter_allowed(findings: Iterable[SecretFinding], allowlist: Collection[tuple[str, str]]) -> list[SecretFinding]`. Allowlist entries are `(path, line_hash)`.

Decisions:
- Token regexes:
  - `ghp_[A-Za-z0-9]{36}` and `github_pat_[A-Za-z0-9_]{22,}`
  - `glpat-[A-Za-z0-9_-]{20,}`
  - `AKIA[0-9A-Z]{16}`
  - `xox[abprs]-[A-Za-z0-9-]{10,}`
  - `-----BEGIN ([A-Z]+ )*PRIVATE KEY-----`
  - JWT: `eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}`
- Token regexes run on every file, decoded with `errors="replace"`.
- The literal-key rule runs only on `.yaml`/`.yml`. The key must match `(?i)^(.*_)?(password|passwd|api_key|apikey|token|secret|client_secret|access_token)$`. The value counts as literal unless it is empty, `null`, `~`, `""` or `''`, starts with `!secret`, `!env_var` or `!input`, or contains `{{` or `{%`.
- A block scalar (`|` or `>`) is literal unless its first content line contains `{{` or `{%`.
- `masked` is the first 2 characters of the value + `"…"` + its length, for example `gh…(40)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_github_token_found(): f = scan_file("a.yaml", b"x: ghp_" + b"a"*36); assert f[0].kind == "github_token" and f[0].line == 1
def test_literal_password_found(): assert scan_file("c.yaml", b"mqtt:\n  password: hunter2\n")[0].kind == "literal_secret"
@pytest.mark.parametrize("v", ["!secret mqtt_pw", "\"{{ states('x') }}\"", "", "!input tok", "null"])
def test_non_literal_values_pass(v): assert scan_file("c.yaml", f"token: {v}\n".encode()) == []
def test_block_scalar_literal_found(): assert scan_file("c.yaml", b"api_key: >\n  abcdef\n")
def test_masked_never_contains_value(): assert "hunter2" not in scan_file("c.yaml", b"password: hunter2")[0].masked
def test_allowlist_filters_by_line_hash(): ...  # same line → filtered; edited value → reported again
def test_scan_binary_file_does_not_crash(): assert scan_file("themes/bg.png", bytes(range(256))*10) == []
def test_private_key_header_in_non_yaml(): assert scan_file("x.txt", b"-----BEGIN OPENSSH PRIVATE KEY-----")
```

- [ ] **Step 2: Run** `pytest tests/test_secret_scan.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement `secret_scan.py`** with the decisions above.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(secret-scan): detect token formats and literal secrets`.

---

### Task 4: Local repository: open/init, branch state, index lock, status

**Files:**
- Create: `custom_components/git_sync/errors.py`, `custom_components/git_sync/gitrepo.py`
- Test: `tests/test_gitrepo.py`, `tests/gitutil.py`, `tests/conftest.py` (fixtures)

**Interfaces:**
- Consumes: `Scope` (Task 2).
- Produces:
  - `errors.py`: `GitSyncError(Exception)` and subclasses `AuthError`, `RemoteUnreachable`, `PushRejected`, `LockHeld`, `BranchMismatch`, `SecretsFound(findings: list[SecretFinding])`, `ConflictsOpen`.
  - `LocalRepo.open(root: Path) -> LocalRepo`, `LocalRepo.init(root: Path, branch: str) -> LocalRepo` (HEAD → `refs/heads/<branch>`, no commits), `LocalRepo.exists(root) -> bool`.
  - `LocalRepo.current_branch() -> str | None` (None when detached), and `LocalRepo.ensure_branch(branch: str) -> None` (raises `BranchMismatch`).
  - `LocalRepo.head() -> bytes | None`, `get_ref(name: bytes) -> bytes | None`, `set_ref(name: bytes, sha: bytes) -> None`.
  - `LocalRepo.lock() -> ContextManager[IndexLock]`. It creates `.git/index.lock` with `O_CREAT|O_EXCL` and raises `LockHeld` if the file exists. `IndexLock.entries` is a mutable dict loaded with `read_index_dict`. `IndexLock.commit()` writes it into the lock file with `write_index_dict` and renames it to `.git/index`. Exiting without `commit()` unlinks the lock.
  - `LocalRepo.tree_files(commit: bytes | None, scope: Scope | None) -> dict[str, tuple[int, bytes]]` (path → (mode, blob sha)). It skips gitlinks and everything under them. `scope=None` means all paths.
  - `@dataclass(frozen=True) WorktreeStatus(added, modified, deleted, denied_tracked: tuple[str, ...])` (named so it never collides with `const.Status`) with `changed` = added+modified+deleted, and `is_clean`.
  - `LocalRepo.status(scope: Scope) -> WorktreeStatus`. Disk blob hashes are cached in memory, keyed by `(path, mtime_ns, size)`. `denied_tracked` lists HEAD entries that match `is_denied`.
- `tests/gitutil.py`:
  - `make_bare(path) -> Path`
  - `make_remote_commit(bare: Path, branch: str, files: dict[str, bytes | None], message="remote") -> bytes` (builds on the current tip; None deletes)
  - `remote_tip(bare, branch) -> bytes | None`
  - `remote_file(bare, branch, path) -> bytes | None`
- `conftest.py` fixtures:
  - `bare_remote` (empty bare repo)
  - `config_dir` (tmp `/config` with `configuration.yaml`, `automations.yaml`, `secrets.yaml`, `.storage/core.config`, `home-assistant_v2.db`)

- [ ] **Step 1: Write the failing tests:**
  - `test_init_sets_branch_without_commits`
  - `test_detached_head_raises_branch_mismatch`
  - `test_other_branch_raises_branch_mismatch`
  - `test_lock_held_raises` (pre-create `.git/index.lock` → `LockHeld`, and the file is untouched afterwards)
  - `test_lock_released_on_exit`
  - `test_status_lists_in_scope_only` (`secrets.yaml` and the db are absent from added)
  - `test_status_detects_modify_and_delete`
  - `test_status_reports_denied_tracked` (HEAD tracks `secrets.yaml` → listed)
- [ ] **Step 2: Run** `pytest tests/test_gitrepo.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `errors.py`, `gitrepo.py` and the test helpers with dulwich `Repo`, `read_index_dict`/`write_index_dict` and `Blob.from_string(...).id` for hashing.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(git): local repo state, index lock and in-scope status`.

---

### Task 5: Commits built from the parent tree

**Files:**
- Modify: `custom_components/git_sync/gitrepo.py`
- Test: `tests/test_gitrepo_commit.py`

**Interfaces:**
- Produces:
  - `LocalRepo.write_commit(parent_tree_commit: bytes | None, changes: Mapping[str, bytes | None], parents: Sequence[bytes], author: str, message: str) -> bytes`. It builds the tree with `dulwich.object_store.commit_tree_changes` from the tree of `parent_tree_commit`, adds the blobs, and returns the commit sha. It does not move any ref. `author` has the form `"Name <email>"`, which is used as both author and committer.
  - `LocalRepo.commit_worktree(scope: Scope, status: WorktreeStatus, author: str, lock: IndexLock) -> bytes | None`. It commits `status.changed` and removes `status.denied_tracked`. The message is `Home Assistant: <n> files changed`, and the body lists each file prefixed by `A `, `M ` or `D `. It moves the branch ref and updates `lock.entries` for the committed paths (stat data from disk, deleted and denied paths removed), then calls `lock.commit()`. It returns None when there is nothing to commit.
  - `LocalRepo.write_tree_commit(tree: bytes, parents: Sequence[bytes], author: str, message: str) -> bytes` (for merge commits).

- [ ] **Step 1: Write the failing tests:**
  - `test_commit_preserves_out_of_scope_entries`: the parent tree has `www/a.js` and `custom_components/x/y.py`. After committing an `automations.yaml` change, `www/a.js` is unchanged, and `custom_components/x/y.py` is removed (deny list) and listed in `denied_tracked`.
  - `test_commit_message_and_body`: the message is `"Home Assistant: 2 files changed\n\nM automations.yaml\nA scripts.yaml\n"`.
  - `test_commit_updates_index_for_committed_paths`: after the commit, `status()` is clean, and the index entry for `automations.yaml` has the new blob sha.
  - `test_commit_keeps_existing_file_mode`: an executable bit in the parent is preserved.
  - `test_commit_leaves_gitlink_untouched`: the parent tree has a gitlink at `esphome` and disk has `esphome/node.yaml`. The commit keeps the gitlink entry and does not add `esphome/node.yaml`.
  - `test_nothing_to_commit_returns_none`.
- [ ] **Step 2: Run** `pytest tests/test_gitrepo_commit.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the three methods. `Scope` itself is unchanged: `status()` and `commit_worktree()` take the gitlink prefixes from `tree_files` and drop any path under them.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(git): commit in-scope changes on top of parent tree`.

---

### Task 6: Remote operations: ls-remote, fetch, push

**Files:**
- Create: `custom_components/git_sync/remote.py`
- Test: `tests/test_remote.py`

**Interfaces:**
- Consumes: `LocalRepo`, errors.
- Produces:
  - `@dataclass(frozen=True) RemoteConfig(url: str, branch: str, username: str | None, token: str | None)` with `__repr__` redacting the token.
  - `default_username(url: str) -> str`: `github.com` → `x-access-token`, a host containing `gitlab` → `oauth2`, otherwise `git`.
  - `ls_remote(cfg) -> bytes | None`: the tip of `refs/heads/<branch>`, or None if the branch is absent or the repo is empty.
  - `fetch(repo: LocalRepo, cfg) -> bytes | None`: fetches only `refs/heads/<branch>` into the object store, sets `refs/git_sync/remote/<branch>` (or removes it when absent), and returns the tip.
  - `push(repo: LocalRepo, cfg, sha: bytes) -> None`: `send_pack` that updates only `refs/heads/<branch>`. It raises `PushRejected` when the remote ref is not an ancestor of `sha` (checked in `update_refs` before sending) or when the server reports an error for the ref. It never forces.
  - Error mapping: HTTP 401/403 and `HTTPUnauthorized` → `AuthError`; connection, timeout and `HangupException` → `RemoteUnreachable`.
- Credentials are passed as `get_transport_and_path(cfg.url, username=..., password=cfg.token, timeout=NETWORK_TIMEOUT)`. The repo config and `origin` are never read or written.

- [ ] **Step 1: Write the failing tests** (the bare remote is used through its filesystem path):
  - `test_ls_remote_empty_returns_none`
  - `test_ls_remote_returns_tip`
  - `test_fetch_sets_git_sync_ref_and_not_origin` (`refs/remotes/origin/*` is untouched, and `.git/config` is byte-identical before and after)
  - `test_push_fast_forward`
  - `test_push_non_fast_forward_raises` (the remote has an unrelated commit → `PushRejected`, and the remote tip is unchanged)
  - `test_default_username` (parametrized over github, gitlab and gitea URLs)
  - `test_repr_hides_token`
  - `test_unreachable_maps_to_error` (a nonexistent path → `RemoteUnreachable`)
- [ ] **Step 2: Run** `pytest tests/test_remote.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement `remote.py`.**
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(remote): ls-remote, fetch and non-forcing push with explicit credentials`.

---

### Task 7: Ancestry and in-memory three-way merge

**Files:**
- Create: `custom_components/git_sync/merge.py`
- Test: `tests/test_merge.py`

**Interfaces:**
- Produces:
  - `class Relation(Enum)`: `SAME`, `REMOTE_MISSING`, `REMOTE_BEHIND` (remote is an ancestor of local), `LOCAL_BEHIND` (local is an ancestor of remote), `DIVERGED`, `UNRELATED` (no merge base).
  - `relation(repo: LocalRepo, local: bytes | None, remote: bytes | None) -> Relation`, using `dulwich.graph.can_fast_forward` and `find_merge_base`.
  - `@dataclass(frozen=True) Conflict(path: str, base: bytes | None, ours: bytes | None, theirs: bytes | None, ours_mode: int | None, theirs_mode: int | None)`. Blob shas, where None means the side is absent.
  - `@dataclass(frozen=True) MergeResult(tree: bytes, conflicts: tuple[Conflict, ...])`.
  - `merge(repo, local: bytes, remote: bytes) -> MergeResult`: `dulwich.merge.three_way_merge(object_store, base, ours, theirs)`. Conflict details come from `MergeConflictInfo` (via `Merger`, or by recomputing the three sides per conflicted path from the base, ours and theirs trees). Nothing touches the working tree or the index.
  - `resolve(repo, result: MergeResult, choices: Mapping[str, Literal["ours", "theirs"]]) -> bytes`: a tree in which every conflicted path is replaced by the chosen side's entry, or removed when that side is absent. It raises `ValueError` if a conflict has no choice. Conflict markers never reach a committed tree.
  - `conflict_diff(repo, c: Conflict, max_lines: int = 40) -> str`: a unified diff from ours to theirs, truncated with `… (n more lines)`. Binary blobs render as `binary file differs`.

- [ ] **Step 1: Write the failing tests:**
  - `test_relation_cases` (each of the six relations)
  - `test_clean_merge_combines_changes` (ours edits `a.yaml`, theirs edits `b.yaml` → the tree has both)
  - `test_same_line_conflict_reported` (with the three shas)
  - `test_resolve_ours_and_theirs`
  - `test_resolve_missing_choice_raises`
  - `test_delete_modify_conflict_resolves_to_deletion` (ours deleted `a.yaml` and theirs modified it → a conflict; choosing `ours` → `a.yaml` is absent from the tree)
  - `test_conflict_diff_truncates`
  - `test_merge_does_not_touch_worktree_or_index` (mtimes and index bytes unchanged)
- [ ] **Step 2: Run** `pytest tests/test_merge.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement `merge.py`.**
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(merge): ancestry relation and in-memory three-way merge`.

---

### Task 8: Engine: outgoing sync

**Files:**
- Create: `custom_components/git_sync/engine.py`
- Test: `tests/test_engine_outgoing.py`

**Interfaces:**
- Consumes: Tasks 2–7.
- Produces:
  - `@dataclass(frozen=True) SyncConfig(remote: RemoteConfig, include: tuple[str, ...], exclude: tuple[str, ...], author_name: str, author_email: str, secret_scan: bool = True, allowlist: frozenset[tuple[str, str]] = frozenset())`.
  - `@dataclass OutgoingResult(committed: bytes | None, files: tuple[str, ...], pushed: bytes | None, remote_tip: bytes | None, conflicts: tuple[Conflict, ...], findings: tuple[SecretFinding, ...], denied_tracked: tuple[str, ...])`.
  - `class SyncEngine(root: Path, cfg: SyncConfig)`:
    - `outgoing_sync() -> OutgoingResult`
    - `fetch() -> bytes | None`
    - `snapshot() -> dict[str, tuple[int, int]]` (in-scope path → (mtime_ns, size))
    - `repo` property

`outgoing_sync` algorithm (decision table; the whole call holds `repo.lock()`):

```
ensure_branch(cfg.remote.branch)
status = repo.status(scope)
if changed or denied_tracked:
    if secret_scan: findings = filter_allowed(scan of changed files that exist, allowlist)
        if findings: return OutgoingResult(findings=..., committed=None) — nothing committed, nothing fetched
    committed = commit_worktree(...)
L = head; R = fetch()
match relation(L, R):
  SAME, LOCAL_BEHIND: no push
  REMOTE_MISSING, REMOTE_BEHIND: push(L)
  DIVERGED: m = merge(L, R)
     clean → M = write_tree_commit(m.tree, [L, R], author, "Merge remote changes into Home Assistant"); push(M); set_ref(refs/git_sync/merged, M)
     conflict → return conflicts, no push
  UNRELATED: raise PushRejected("remote history is unrelated")
```

Fast path: if `refs/git_sync/merged` equals R and L is unchanged since that merge (R's first parent == L), the relation is treated as SAME.

- [ ] **Step 1: Write the failing tests** (an engine on `config_dir` + `bare_remote`, with an initial commit pushed by a helper):
  - `test_ha_change_is_committed_and_pushed` (the remote file equals the disk file)
  - `test_no_change_no_commit`
  - `test_secret_blocks_commit_and_push` (HEAD and the remote tip are unchanged, and the finding is returned)
  - `test_allowlisted_secret_is_committed`
  - `test_remote_ahead_is_not_merged_or_pushed` (LOCAL_BEHIND: HEAD and the working tree are unchanged)
  - `test_diverged_clean_merge_pushed_worktree_untouched` (the remote tip is the merge commit with parents [L, R], local HEAD is still L, the disk is unchanged, and `refs/git_sync/merged` is set)
  - `test_diverged_conflict_not_pushed` (the remote tip is still R, and the conflicts are returned)
  - `test_out_of_scope_remote_files_preserved` (the remote adds `www/x.js`, and after the merge push the remote still has it while the disk does not)
  - `test_denied_tracked_file_untracked_on_disk_kept`
  - `test_lock_held_skips` (raises `LockHeld`, and nothing changes)
- [ ] **Step 2: Run** `pytest tests/test_engine_outgoing.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `SyncEngine.__init__`, `outgoing_sync`, `fetch` and `snapshot`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(engine): outgoing sync with secret scan and in-memory merge`.

---

### Task 9: Engine: incoming changes summary

**Files:**
- Modify: `custom_components/git_sync/engine.py`
- Test: `tests/test_engine_incoming.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) IncomingCommit(sha: str, author: str, date: datetime, message: str)` (first line of the message).
  - `@dataclass(frozen=True) FileChange(path: str, change: Literal["added", "modified", "deleted"], added_lines: int | None, removed_lines: int | None)`. None means binary.
  - `@dataclass(frozen=True) Incoming(installed: bytes, latest: bytes, commits: tuple[IncomingCommit, ...], files: tuple[FileChange, ...], not_applied: tuple[str, ...])`.
  - `SyncEngine.incoming() -> Incoming | None`. It returns None when `refs/git_sync/remote/<branch>` is missing or equals HEAD, or when HEAD is not an ancestor of the remote tip (a pending conflict or an unpushed state). `commits` are those reachable from the remote tip but not from HEAD, newest first, capped at 50. `files` is the in-scope diff of HEAD tree vs remote tree. `not_applied` holds the out-of-scope paths changed in that diff.
  - `render_release_notes(inc: Incoming) -> str` (Markdown): a "Commits" list, a "Files" list with `+a −r` or `binary`, and a "Will not be applied (outside sync scope)" list.

- [ ] **Step 1: Write the failing tests:**
  - `test_no_incoming_when_in_sync`
  - `test_incoming_lists_commits_and_files`
  - `test_incoming_marks_binary_files`
  - `test_out_of_scope_listed_as_not_applied`
  - `test_after_clean_merge_incoming_shows_remote_changes_only` (HA's own changes in the merge commit are not listed as file changes, because the working tree already matches them)
  - `test_release_notes_render` (snapshot string)
- [ ] **Step 2: Run** `pytest tests/test_engine_incoming.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** with `dulwich.diff_tree.tree_changes` and `difflib` line counts. Count lines only for UTF-8-decodable blobs.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(engine): incoming changes summary and release notes`.

---

### Task 10: Backups and engine Install

**Files:**
- Create: `custom_components/git_sync/backups.py`
- Modify: `custom_components/git_sync/engine.py`
- Test: `tests/test_backups.py`, `tests/test_engine_install.py`

**Interfaces:**
- Produces:
  - `backups.create(root: Path, files: Iterable[str], old_sha: str, new_sha: str, now: datetime) -> str` returns the backup name `YYYYMMDD-HHMMSS`. It writes `/config/.git_sync/backups/<name>/<path>` for each file that exists, plus `manifest.json` `{"old_sha", "new_sha", "created", "files": [{"path", "existed": bool}]}`.
  - `backups.prune(root, keep=BACKUPS_KEPT) -> None`.
  - `backups.list_names(root) -> list[str]`, newest first.
  - `backups.restore(root, name: str | None = None) -> list[str]`. It restores the latest backup by default: it writes the backed-up files, deletes files recorded with `existed: false`, and returns the changed paths. It refuses any manifest path that is not `Scope`-safe (denied paths or `..` segments).
  - `@dataclass(frozen=True) InstallResult(old: bytes, new: bytes, files: tuple[str, ...], backup: str | None)`.
  - `SyncEngine.install(now: datetime) -> InstallResult`:
    1. Run `outgoing_sync()`. Findings raise `SecretsFound`, and conflicts raise `ConflictsOpen`.
    2. Recompute `incoming()`. If it is None, raise `GitSyncError("nothing to install")`.
    3. Back up the in-scope changed paths.
    4. Under `repo.lock()`, write the added and modified files (temp file + `os.replace`, creating parent dirs) and delete the deleted files (removing empty parent dirs only if they are within scope prefixes).
    5. Move the branch ref to the remote tip.
    6. Reset `lock.entries` to the new HEAD tree (refreshing stat data for in-scope files that match disk), then `lock.commit()`.
    7. Prune the backups.
  - `SyncEngine.restore_backup(name: str | None) -> list[str]` delegates to `backups.restore`.

- [ ] **Step 1: Write the failing tests:**
  - `backups`:
    - `test_create_and_restore_roundtrip` (including a file added by the install, which restore deletes)
    - `test_prune_keeps_ten`
    - `test_restore_rejects_traversal`
  - `install`:
    - `test_install_writes_in_scope_only` (the remote changes `automations.yaml` and `www/x.js` → only `automations.yaml` is written, and `www/x.js` is never created)
    - `test_install_moves_head_and_status_clean`
    - `test_install_backs_up_changed_files`
    - `test_install_runs_outgoing_first` (a local uncommitted change is committed and merged, then present on disk after install)
    - `test_install_blocked_by_conflict_raises`
    - `test_install_never_touches_secrets_or_storage` (the remote adds `secrets.yaml` and `.storage/x` → the disk is unchanged)
    - `test_interrupted_install_recovers_cleanly` (simulate a crash: write the files, but monkeypatch the ref move to raise; then `outgoing_sync()` → clean, nothing lost, and a later `install()` succeeds)
- [ ] **Step 2: Run** `pytest tests/test_backups.py tests/test_engine_install.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `backups.py` and `SyncEngine.install`/`restore_backup`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(engine): install with backups, in-scope-only writes`.

---

### Task 11: Engine: first sync and conflict resolution

**Files:**
- Modify: `custom_components/git_sync/engine.py`
- Test: `tests/test_engine_first_sync.py`, `tests/test_engine_resolve.py`

**Interfaces:**
- Produces:
  - `class FirstSyncKind(Enum)`: `REMOTE_EMPTY`, `SHARED_HISTORY`, `UNRELATED`.
  - `@dataclass(frozen=True) FirstSyncPlan(kind: FirstSyncKind, remote_tip: bytes | None, will_change: tuple[FileChange, ...], denied_tracked: tuple[str, ...], new_repo: bool)`. `will_change` is the in-scope diff of the remote tree vs the working-tree state, so it shows what will be overwritten in the branch.
  - `SyncEngine.plan_first_sync() -> FirstSyncPlan`. It inits nothing and fetches. When there is no `.git`, it plans against an empty local state.
  - `SyncEngine.apply_first_sync(plan: FirstSyncPlan) -> OutgoingResult`.
    - It inits the repo with the configured branch if it is missing.
    - `UNRELATED`: if a local HEAD exists, it sets `refs/git_sync/pre-adopt` to it. It sets the branch ref to `remote_tip` without touching the working tree, and sets the index to that tree. Then it runs `outgoing_sync()`. Because status is computed against the new HEAD, in-scope files missing on disk become deletions.
    - `REMOTE_EMPTY` and `SHARED_HISTORY`: it runs `outgoing_sync()`.
    - A plan whose `remote_tip` no longer matches `ls_remote` raises `GitSyncError("remote changed, review again")`.
  - `SyncEngine.conflicts() -> tuple[Conflict, ...]` recomputes the conflicts from HEAD and the remote tip. It holds no state.
  - `SyncEngine.resolve_conflicts(choices: Mapping[str, Literal["ours", "theirs"]]) -> bytes`. It runs `merge` → `resolve` → `write_tree_commit([L, R])` → `push`, then sets `refs/git_sync/merged`. HEAD and the working tree are unchanged.

- [ ] **Step 1: Write the failing tests:**
  - `test_first_sync_remote_empty_pushes_in_scope_files` (the remote has `automations.yaml` and lacks `secrets.yaml` and the db)
  - `test_first_sync_new_local_repo_unrelated_remote` (the remote has `old.yaml`, which is absent on disk → the pushed tip deletes `old.yaml` and has the remote tip as its parent, and the disk is untouched)
  - `test_first_sync_existing_repo_unrelated_keeps_pre_adopt_ref`
  - `test_first_sync_shared_history_commits_local_changes`
  - `test_first_sync_changes_nothing_on_disk` (a hash of every file under `config_dir` is identical before and after, in all three kinds)
  - `test_first_sync_plan_lists_overwrites`
  - `test_first_sync_stale_plan_raises`
  - `resolve`:
    - `test_resolve_keep_ha_pushes_ha_version`
    - `test_resolve_use_remote_applies_only_on_install` (the disk is unchanged after resolve, and after `install()` the disk has the remote version)
    - `test_conflicts_recomputed_each_call`
- [ ] **Step 2: Run** `pytest tests/test_engine_first_sync.py tests/test_engine_resolve.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the four methods.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(engine): first sync (HA is source of truth) and conflict resolution`.

---

### Task 12: Coordinator, setup entry and outgoing sync in HA

**Files:**
- Create: `custom_components/git_sync/coordinator.py`
- Modify: `custom_components/git_sync/__init__.py`, `strings.json`, `translations/en.json`
- Test: `tests/test_coordinator.py`, `tests/conftest.py` (fixture `setup_entry(hass, config_dir, bare_remote, **options) -> MockConfigEntry`, with `hass.config.config_dir = str(config_dir)` and an already-initialised repo pushed to the bare remote)

**Interfaces:**
- Consumes: `SyncEngine` (Tasks 8–11).
- Produces:
  - `@dataclass GitSyncData(status: Status, head: str | None, remote_tip: str | None, incoming: Incoming | None, conflicts: tuple[Conflict, ...], findings: tuple[SecretFinding, ...], last_push: datetime | None, last_fetch: datetime | None, error: str | None)`.
  - `class GitSyncCoordinator(DataUpdateCoordinator[GitSyncData])`:
    - `__init__(hass, entry)`
    - `async_sync_now()`: outgoing + fetch, then refresh.
    - `async_fetch()`: fetch only, then refresh.
    - `async_install() -> InstallResult`
    - `async_resolve(choices)`
    - `async_restore_backup(name)`
    - `engine` property, and `repo_slug: str` (last URL path segment without `.git`, slugified, for example `ha_backup`)
  - `entry.runtime_data = coordinator` (`type GitSyncConfigEntry = ConfigEntry[GitSyncCoordinator]`).
- Behaviour:
  - One `asyncio.Lock` serialises all engine calls. Each call is `async_add_executor_job` inside `asyncio.timeout(CYCLE_TIMEOUT)`.
  - Change detection: `async_track_time_interval` every `CHANGE_POLL_SECONDS` compares `engine.snapshot()` with the last snapshot. On a difference it (re)schedules a debounced outgoing sync `debounce` seconds later with `async_call_later`. The fallback scan interval and the fetch interval are separate timers. The coordinator's own `update_interval` is None: all scheduling is explicit.
  - Status mapping: findings → `blocked_secret`; conflicts → `conflict`; a raised `GitSyncError`/timeout → `error`; incoming not None → `incoming`; else `in_sync`. During a push the status is set to `pushing` and listeners are notified.
  - `LockHeld` → skip silently and retry on the next tick, keeping the status unchanged.
  - Fires `git_sync_pushed` with `{entry_id, sha, files}` when `pushed` is set.
  - Backoff: after a `RemoteUnreachable`/`AuthError` the fetch delay doubles up to 1 h, and it resets on success.
  - Issues (`homeassistant.helpers.issue_registry`), each created on the condition and deleted when it clears:
    - `auth_failed_<entry_id>` after 3 consecutive `AuthError`s
    - `push_rejected_<entry_id>` on `PushRejected`
    - `branch_mismatch_<entry_id>` on `BranchMismatch`
    - `denied_tracked_<entry_id>` (not fixable, lists paths, explains that they remain in history)
  - The conflict and secret issues are created here as `is_fixable=True` with ids `conflict_<entry_id>` and `secret_<entry_id>`. Their flows come in Tasks 15–16.
  - `async_setup_entry` builds the coordinator, does a first refresh in the background (setup never blocks on network), forwards the platforms that exist so far (none in this task; Task 14 adds `update`, Task 17 adds `sensor`). Services are registered in Task 17, not here. `async_unload_entry` cancels the timers.

- [ ] **Step 1: Write the failing tests** (with `freezer`/`async_fire_time_changed`):
  - `test_file_change_pushed_after_debounce`: edit `automations.yaml`; advance 15 s → not pushed; advance 60 s more → the remote has the change and a `git_sync_pushed` event was fired.
  - `test_repeated_edits_restart_debounce`
  - `test_status_blocked_secret_and_issue_created`
  - `test_status_conflict_and_issue_created`
  - `test_push_rejected_raises_issue` (the remote is force-replaced with an unrelated history)
  - `test_auth_issue_after_three_failures` (patch `remote.fetch` to raise `AuthError`)
  - `test_branch_switch_pauses_with_issue`
  - `test_lock_held_skips_cycle`
  - `test_engine_runs_in_executor` (patch `hass.async_add_executor_job` and assert that every engine call goes through it)
  - `test_unload_cancels_timers`
- [ ] **Step 2: Run** `pytest tests/test_coordinator.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `coordinator.py` and `__init__.py`, with the issue strings in `strings.json` (and copied to `translations/en.json`).
- [ ] **Step 4: Run** `pytest -v`. Expected: PASS (the full suite).
- [ ] **Step 5: Commit** `feat: coordinator with change detection, debounce and outgoing sync`.

---

### Task 13: Config flow and options flow

**Files:**
- Modify: `custom_components/git_sync/config_flow.py`, `strings.json`, `translations/en.json`
- Test: `tests/test_config_flow.py`

**Interfaces:**
- Consumes: `remote.ls_remote`, `LocalRepo`, `SyncEngine.plan_first_sync/apply_first_sync`, `Scope`.
- Steps:
  1. `user` (remote) takes `url`, `branch` (default `main`), `username` (optional) and `token` (password selector). The URL scheme must be in `const.ALLOWED_URL_SCHEMES`, read at call time via the module (`from . import const` … `const.ALLOWED_URL_SCHEMES`) so tests can monkeypatch it, otherwise the error is `invalid_url`. `ls_remote` runs in the executor: `AuthError` → `invalid_auth`, and `RemoteUnreachable` → `cannot_connect`. The unique id is the normalised URL + branch, and a duplicate aborts with `already_configured`.
  2. `local_repo` is a form with no fields that shows the description placeholders `{state}`: either "existing repository on branch X, remotes: …" or "a new repository will be initialised". A detached HEAD or a different branch aborts with `branch_mismatch`, which names both branches.
  3. `scope` takes `include` and `exclude` (text selectors, multiple), `author_name` (default `Home Assistant`) and `author_email` (default `git-sync@homeassistant.local`).
  4. `confirm` calls `plan_first_sync()` and shows the kind, `will_change` (capped at 50 lines + "…and n more") and `denied_tracked`. On submit it calls `apply_first_sync(plan)`: a stale plan → `remote_changed` error, back to `confirm`. Then it creates the entry with `data` = url, branch, username, token and `options` = scope, author and the interval defaults.
- Options flow:
  - `init` takes include, exclude, author, debounce, scan interval, fetch interval and secret scan.
  - Turning the secret scan off → the `confirm_disable_secret_scan` step (checkbox `confirm` must be true).
  - Widening the scope → the `confirm_scope` step lists the newly in-scope paths whose content differs from HEAD (or that are untracked). If there are none, the step is skipped.
  - `url`, `branch` and `token` are reconfigured through a `reconfigure` step that runs the same validation as `user` (the repository location never changes).
- Tests set `const.ALLOWED_URL_SCHEMES` to `("https", "file")` with monkeypatch and use `file://<bare>` URLs. Everything else stays real.

- [ ] **Step 1: Write the failing tests:**
  - `test_full_flow_remote_empty_creates_entry_and_pushes`
  - `test_invalid_scheme`
  - `test_invalid_auth` (patch `ls_remote` → `AuthError`)
  - `test_cannot_connect`
  - `test_branch_mismatch_aborts`
  - `test_existing_repo_origin_untouched` (`.git/config` is byte-identical after the flow)
  - `test_unrelated_history_confirm_shows_overwrites`
  - `test_flow_changes_nothing_on_disk`
  - `test_duplicate_aborts`
  - `test_options_disable_secret_scan_requires_confirm`
  - `test_options_widen_scope_lists_new_files`
  - `test_reconfigure_token`
- [ ] **Step 2: Run** `pytest tests/test_config_flow.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement the flows** and the strings (step titles and descriptions, errors and aborts listed above).
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(config-flow): setup with first sync confirmation and options flow`.

---

### Task 14: Update entity, Install, config check and notification

**Files:**
- Create: `custom_components/git_sync/update.py`
- Modify: `coordinator.py` (`async_install`), `strings.json`
- Test: `tests/test_update.py`

**Interfaces:**
- Consumes: `GitSyncCoordinator`, `Incoming`, `render_release_notes`, `InstallResult`.
- Produces:
  - `GitSyncUpdate(CoordinatorEntity, UpdateEntity)` with `_attr_has_entity_name = True` and `name = None`. The device is named `Git Sync <repo_slug>`, so the entity id is `update.git_sync_<repo_slug>`. The supported features are `INSTALL | RELEASE_NOTES`. Skip is native.
  - `installed_version` is the 7-character HEAD sha. `latest_version` is the 7-character remote tip when `incoming` is not None, otherwise the installed version. `release_summary` is at most 255 characters (for example `3 commits, 2 files`). `async_release_notes()` returns `render_release_notes`. `in_progress` is True while installing.
  - `async_install(version, backup, **kwargs)` → `coordinator.async_install()`:
    - `ConflictsOpen` → `HomeAssistantError` (translation key `conflict_open`, pointing to Repairs), and `SecretsFound` → `HomeAssistantError` (`secret_blocked`).
    - After a successful install:
      1. Run `homeassistant.helpers.check_config.async_check_ha_config_file(hass)`.
      2. Create the persistent notification `git_sync_install_<entry_id>`, which holds: old→new sha, the files, the config check result (errors listed), reload hints, and a line on how to restore (`git_sync.restore_backup`).
      3. If the check failed, create the fixable issue `config_check_failed_<entry_id>` (flow in Task 16).
      4. Fire `git_sync_installed` `{entry_id, old_sha, new_sha, files}`.
      5. Refresh.
  - `reload_hints(files: Sequence[str]) -> list[str]`:
    - `automations.yaml` → `automation.reload`
    - `scripts.yaml` → `script.reload`
    - `scenes.yaml` → `scene.reload`
    - `configuration.yaml` or `packages/**` → "Restart Home Assistant"
    - other `*.yaml` → "Reload the affected integration or restart"
    - `themes/**` → `frontend.reload_themes`
    - `blueprints/**` → "Reload automations/scripts using the blueprint"
    - `esphome/*` → "Recompile/upload in ESPHome"
  - No reload or restart is ever called.

- [ ] **Step 1: Write the failing tests:**
  - `test_entity_id_and_versions_in_sync`
  - `test_incoming_shows_latest_and_release_notes`
  - `test_install_applies_files_and_fires_event` (capture events; assert that no `homeassistant.restart` or `*.reload` service was called)
  - `test_install_creates_notification_with_hints`
  - `test_failed_config_check_creates_issue` (patch the check to return errors)
  - `test_install_blocked_by_conflict_raises_ha_error`
  - `test_reload_hints` (parametrized)
- [ ] **Step 2: Run** `pytest tests/test_update.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `update.py` and the coordinator's install path.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(update): update entity with release notes and user-triggered install`.

---

### Task 15: Conflict repair flow

**Files:**
- Create: `custom_components/git_sync/repairs.py`
- Modify: `strings.json`
- Test: `tests/test_repairs_conflict.py`

**Interfaces:**
- Consumes: `coordinator.engine.conflicts()`, `merge.conflict_diff`, `coordinator.async_resolve(choices)`.
- Produces:
  - `async_create_fix_flow(hass, issue_id, data)` dispatches on the issue id prefix: `conflict_` → `ConflictRepairFlow`, `secret_` → `SecretRepairFlow` (Task 16), `config_check_failed_` → `RestoreRepairFlow` (Task 16). The issue's `data` carries `entry_id`.
  - `ConflictRepairFlow(RepairsFlow)`:
    - `async_step_init` recomputes the conflicts in the executor; if there are none, it ends with `abort("no_conflicts")` and deletes the issue.
    - It runs one `async_step_file` per conflict. The description placeholders are `path`, `ha_commit` and `remote_commit` (short sha + subject), plus `diff` (`conflict_diff` in a fenced code block). The form has a single `choice` select with the options `ours` ("Keep Home Assistant version") and `theirs` ("Use remote version").
    - After the last file it calls `async_resolve(choices)` and ends with `create_entry`. A `PushRejected`/`GitSyncError` shows the error `resolve_failed` and restarts at `init`.
    - The flow's text says that remote versions reach `/config` only on the next Install.

- [ ] **Step 1: Write the failing tests:**
  - `test_conflict_flow_two_files_mixed_choices`: create a conflict on `a.yaml` and `b.yaml`, go through the flow choosing ours then theirs → the remote has HA's `a.yaml` and the remote's `b.yaml`, the disk is unchanged, the issue is deleted after a refresh, and the Update entity shows `b.yaml` incoming.
  - `test_flow_aborts_when_conflict_gone`
  - `test_diff_placeholder_truncated`
  - `test_resolve_failure_shows_error`
- [ ] **Step 2: Run** `pytest tests/test_repairs_conflict.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement `repairs.py`** with the conflict flow and the strings.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(repairs): per-file conflict resolution flow`.

---

### Task 16: Secret allow-list and restore repair flows

**Files:**
- Modify: `custom_components/git_sync/repairs.py`, `coordinator.py`, `strings.json`
- Test: `tests/test_repairs_secret.py`, `tests/test_repairs_restore.py`

**Interfaces:**
- Allow-list storage: `homeassistant.helpers.storage.Store(hass, 1, f"git_sync.allowlist.{entry_id}")` holding `{"entries": [[path, line_hash], ...]}`. The coordinator loads it at setup and passes it as `SyncConfig.allowlist`.
- `coordinator.async_allow(findings: Sequence[SecretFinding])` adds the findings, saves the store, and re-runs the outgoing sync.
- `SecretRepairFlow`:
  - `init` lists the current findings as `path:line kind masked`.
  - The menu offers `fixed` ("I moved the value to secrets.yaml, check again") → re-run the sync. If findings remain, it shows the error `still_found`.
  - It also offers `allow` → a multi-select of the findings to allow → `async_allow`.
- `RestoreRepairFlow`: `init` shows the latest backup name and files. Submitting calls `coordinator.async_restore_backup(None)`, which restores and then runs `async_sync_now()` so the restored files are pushed as HA changes. It then deletes the issue.

- [ ] **Step 1: Write the failing tests:**
  - `test_secret_fixed_path`: the user edits the file to `!secret`, chooses `fixed` → committed and the issue is cleared.
  - `test_secret_still_found_error`
  - `test_secret_allow_persists_across_reload` (unload/reload the entry → still allowed)
  - `test_restore_flow_restores_and_pushes`
- [ ] **Step 2: Run** `pytest tests/test_repairs_secret.py tests/test_repairs_restore.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** both flows, the store and `async_allow`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(repairs): secret allow-list and restore-backup flows`.

---

### Task 17: Sensors, services, diagnostics

**Files:**
- Create: `custom_components/git_sync/sensor.py`, `services.py`, `services.yaml`, `diagnostics.py`
- Modify: `__init__.py`, `strings.json`
- Test: `tests/test_sensor.py`, `tests/test_services.py`, `tests/test_diagnostics.py`

**Interfaces:**
- Sensors (`has_entity_name`, same device as the Update entity):
  - `last_push` and `last_fetch` (`SensorDeviceClass.TIMESTAMP`)
  - `status` (`SensorDeviceClass.ENUM`, `options` = the six Status values, `translation_key="status"`)
  - Entity ids: `sensor.git_sync_<slug>_last_push`, `_last_fetch` and `_status`.
- Services, registered in `async_setup` (the integration level, not per entry):
  - `sync_now` and `fetch` take an optional `config_entry_id` (config entry selector). The default is all loaded entries.
  - `restore_backup` takes `config_entry_id` (required when there is more than one entry) and an optional `backup` (string; default latest).
  - Errors are raised as `ServiceValidationError` with translation keys.
- `diagnostics.async_get_config_entry_diagnostics` returns the entry data and options redacted with `async_redact_data(..., {"token", "username"})`, plus `GitSyncData` (status, shas, conflict paths, finding paths and lines only, never values), `backups.list_names`, the branch, and the dulwich version.

- [ ] **Step 1: Write the failing tests:**
  - `test_sensors_created_with_ids`
  - `test_status_sensor_enum_options`
  - `test_last_push_updates_after_push`
  - `test_sync_now_service_pushes`
  - `test_fetch_service_updates_update_entity`
  - `test_restore_backup_service_latest_and_named`
  - `test_restore_unknown_backup_raises_validation_error`
  - `test_diagnostics_redacts_token` (the token string does not occur anywhere in the JSON dump)
- [ ] **Step 2: Run** `pytest tests/test_sensor.py tests/test_services.py tests/test_diagnostics.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the sensors, services and diagnostics.
- [ ] **Step 4: Run** `pytest -v && ruff check .`. Expected: all PASS.
- [ ] **Step 5: Commit** `feat: sensors, services (sync_now, fetch, restore_backup) and diagnostics`.

---

### Task 18: README, release workflow, v0.1.0

**Files:**
- Create: `README.md`, `.github/workflows/release.yml`, `custom_components/git_sync/brand/icon.png` (256×256, simple git-branch glyph)
- Test: CI (hassfest + HACS + pytest green on the PR)

**Interfaces:** none (documentation).

- [ ] **Step 1: Write the README sections** (from spec §8):
  - What it does (both directions, Install-only incoming)
  - What it never touches (the deny list verbatim, `.storage/` not synced, no reloads or restarts, no force-push)
  - Install via HACS custom repository
  - A GitHub fine-grained token with Contents read/write on one repo
  - The setup walkthrough, including what first sync does ("Home Assistant is the source of truth")
  - Scope and globs (root-anchored semantics)
  - Conflicts
  - Secret scan and allow list
  - Backups and restore
  - Migrating from a manual git setup (origin is left as-is, SSH keeps working for manual use, nested `esphome/.git` is handled)
  - Entities, services and events
  - An example automation that runs `automation.reload` on `git_sync_installed` when `automations.yaml` is in `trigger.event.data.files`
  - Limitations (spec §3)
- [ ] **Step 2: `release.yml`:** on a published release, zip `custom_components/git_sync` into `git_sync.zip` and upload it as a release asset. Set `hacs.json` `"zip_release": true` and `"filename": "git_sync.zip"`.
- [ ] **Step 3: Run** `pytest && ruff check .` locally. Push, open a PR, and confirm that hassfest, HACS and tests are green.
- [ ] **Step 4: Commit** `docs: README and release workflow`, merge, and tag `v0.1.0` with a GitHub release (notes: the first public version, plus the brands submission still to do).

---

## Self-review notes

- Spec coverage:
  - §7.1 → T13 + T11
  - §7.2 → T2 + T5 + T12 (the denied issue)
  - §7.3 → T8 + T12
  - §7.4 → T9 + T10 + T14
  - §7.5 → T7 + T11 + T15
  - §7.6 → T3 + T8 + T16
  - §7.7 → T14 + T17
  - §7.8 → T5 (tree from parent), T4 (re-read state, index.lock), T13 (scope widening), T10/T16/T17 (restore)
  - §7.9 → T6 + T12
  - §8 → T1 + T18
  - §10 → T6 (origin untouched), T13 (existing repo), T2/T5 (nested esphome)
- Deliberate implementation calls (spec §9 leaves them to the builder):
  - Restore after a failed check uses a fixable Repair issue; reload hints are notification text, not buttons.
  - The allow-list lives in an HA `Store`.
  - Change detection is a 15 s mtime/size poll.
  - `refs/git_sync/pre-adopt` protects old local history on first sync.
