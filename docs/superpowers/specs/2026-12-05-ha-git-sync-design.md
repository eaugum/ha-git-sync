# Git Sync for Home Assistant — Design

Date: 2026-12-05
Status: Draft, awaiting approval

## 1. Intent

Home Assistant users who keep their configuration in a git repository (GitHub, GitLab, Gitea, …) today have to commit, push and pull by hand from an SSH terminal. Existing tools only go one way: the official *Git pull* app pulls (and breaks or overwrites when the UI has changed files), and exporter apps only push.

Git Sync is a **custom integration, distributed through HACS**, that keeps `/config` and a remote git repository in sync in both directions:

- **Home Assistant → remote:** changes made in HA (UI edits to automations, scripts, YAML edits in an editor) are committed and pushed automatically.
- **Remote → Home Assistant:** new commits on the remote are fetched and shown as an **Update entity**. Nothing is written to `/config` until the user presses **Install**. Nothing is reloaded or restarted by the integration.

The why: a repository that always reflects what runs in HA, and a safe way to edit configuration elsewhere (a laptop, GitHub's web editor, an AI assistant) and bring it back — **with the user in control of every incoming change**.

It is a public project meant for any HA user, not only the author's setup. All code and documentation are in English.

## 2. Goals

1. Automatic commit + push of HA-side changes to a configured branch.
2. Periodic fetch of the remote; pending incoming changes exposed as an Update entity with readable release notes (commit list, changed files).
3. Install applies incoming changes to `/config` only when the user asks.
4. Conflicts (same lines changed on both sides) are resolved **per file, inside HA**: "Keep Home Assistant version" or "Use remote version".
5. Works on every install type (HA OS, Supervised, Container, Core).
6. Fully configured through the UI (config flow + options flow).
7. Safe by default: secrets and private data never leave the instance.

## 3. Non-goals

- Syncing `.storage/` (UI-managed dashboards, helpers, registries). Out of scope; documented.
- Reloading or restarting HA after Install. The integration fires an event so users *can* automate it themselves.
- SSH-key authentication (HTTPS + token only in v1).
- Host-specific features (opening pull requests, GitHub API calls).
- Submodules, Git LFS, multiple remotes, multiple branches per entry.
- A git client UI (history browser, arbitrary diffs).

## 4. Anti-goals (failure even if it "works")

- A secret, key, token or database is pushed to a remote.
- A file in `/config` is changed or deleted without the user pressing Install or choosing a conflict resolution.
- HA's event loop is blocked or HA becomes slow because of git work.
- A local change made in HA is lost (silently overwritten by remote content).
- Files outside the sync scope are touched (read for commit or written on Install).

## 5. Constraints

- Runs inside the HA Core process. No external `git` binary may be assumed. Use **dulwich** (pure-Python git; v1.2.x has fetch, push, three-way merge with structured conflict details).
- All git and filesystem work runs in the executor with timeouts; network operations are cancellable.
- HACS requirements: public repo, `hacs.json`, `manifest.json` with `requirements`, versioned GitHub releases, brand assets.
- Must handle the common case of an **existing** `/config/.git` (users who set up git manually), including one with a different `origin` URL or SSH remote.
- Large `/config` folders (multi-GB databases, `custom_components/`, `www/`) must not slow scans: only paths in scope are ever walked.

## 6. Approaches considered

| | Approach | Trade-off | Decision |
|---|---|---|---|
| A | **Custom integration (HACS)**, dulwich, Update entity | Works on all install types; native HA UX (Update entity, Repairs, services). Git runs in the HA process, so it needs careful executor/timeout use. | **Chosen** — widest reach, and the Update entity's Install button is the control model the user asked for. |
| B | HA app (add-on) with real `git` + SSH | Robust, mature git. HA OS/Supervised only; control has to be built from notifications instead of native entities. | Rejected — excludes Container/Core users. |
| C | GitHub Action pushing into HA | Requires HA reachable from the internet; does not cover HA → remote. | Rejected. |

Conflict handling options considered: (1) push HA's version to a side branch and resolve on the host, (2) resolve per file inside HA, (3) stop and resolve in a terminal. **User chose (2).**

Apply behaviour options considered: (A) install + reload + restart automatically, (B) install + reload, ask before restart, (C) only bring files in, user reloads/restarts. **User chose (C): "I must be in control."**

## 7. Design

### 7.1 Configuration (config flow)

One config entry per repository (in practice one per instance).

Step 1 — Remote:
- Remote URL (HTTPS).
- Branch (default `main`).
- Username (optional; defaults to `x-access-token`/`oauth2` style per host) and access token (stored in the config entry; never logged).
- The flow validates by doing an authenticated `ls-remote`.

Step 2 — Local repository:
- If `/config/.git` exists: show its current branch and remote(s), and use it. Git Sync uses the URL and token from its own config, passed explicitly on each operation; it **does not rewrite** the user's `origin` (so manual SSH workflows keep working).
- If the checked-out branch is not the configured branch, or `HEAD` is detached: abort setup with a clear error. Git Sync never switches branches.
- If `/config/.git` does not exist: initialise one.

**First sync — Home Assistant is the source of truth** (user decision). The files on disk are what runs, so on setup:
- Remote branch empty: commit the in-scope files and push.
- Remote branch has commits and shares history with local `HEAD`: normal outgoing sync (7.3); local uncommitted in-scope changes are committed as HA changes.
- Remote branch has commits but no shared history (new local repo, or unrelated histories): fetch the remote tip, point the local branch at it **without touching the working tree**, then commit the in-scope working-tree state on top (in-scope files missing locally become deletions) and push. The remote's previous content stays in history. The setup flow shows a summary of what will be overwritten in the branch before the user confirms.
- Nothing in `/config` is changed by setup.

Step 3 — Scope and author:
- Included paths (glob list). Default: `*.yaml`, `packages/**`, `themes/**`, `blueprints/**`, `esphome/*.yaml`.
- Extra excluded paths (glob list).
- Commit author name and email.

Options flow: everything above except the repository location, plus intervals:
- Push debounce (default 60 s after the last detected change).
- Fallback scan interval (default 5 min).
- Fetch interval (default 10 min).
- Secret scan on/off (default on; turning off needs an explicit confirmation).

### 7.2 Scope and the hard deny list

A path is synced if it matches an include glob, does not match a user exclude, does not match `.gitignore`, and does not match the **hard deny list**. The hard deny list cannot be overridden by configuration:

`secrets.yaml`, `**/secrets.yaml`, `.storage/**`, `.cloud/**`, `.git/**`, `*.db`, `*.db-*`, `*.log*`, `*.key`, `*.pem`, `id_*`, `.ssh/**`, `ssh/**`, `zigbee2mqtt/**`, `deps/**`, `tts/**`, `.cache/**`, `custom_components/**`, `.HA_VERSION`, `.git_sync/**`.

If a file already tracked in the repository matches the deny list, Git Sync stops tracking it (removes it from the index in its next commit, leaves the file on disk) and raises a Repair issue explaining that it may still exist in history.

### 7.3 HA → remote (outgoing)

Triggers: file-change detection on in-scope paths (polling mtime/size of the in-scope set; no inotify dependency), debounced; the fallback scan interval; service `git_sync.sync_now`.

Steps:
1. Compute the in-scope working-tree status against `HEAD` (added, modified, deleted).
2. Secret scan the changed files (7.6). On a hit: do not commit, raise a Repair issue, stop.
3. Commit with message `Home Assistant: <n> files changed` and a body listing the files; author from config.
4. Fetch the remote branch.
5. If the remote tip is an ancestor of local `HEAD`: push.
6. If the remote has commits that are not yet installed: do a **three-way merge in the object store** (dulwich, no working-tree changes) of local `HEAD` and the remote tip.
   - Clean merge: create the merge commit, push it, and record it as `refs/git_sync/merged`. Local `HEAD` and the working tree stay unchanged; the Update entity still shows the incoming changes. On Install the working tree moves to the remote tip, which already contains HA's own changes, so nothing is lost.
   - Conflict: do not push. Raise the conflict Repair issue (7.5).

The remote branch therefore always contains HA's latest state (except while a conflict is open), even before the user installs incoming changes.

### 7.4 Remote → HA (incoming) and the Update entity

Entity: `update.git_sync_<repo>`.

- `installed_version`: short SHA of the commit the working tree matches.
- `latest_version`: short SHA of the remote branch tip.
- `release_summary` / release notes: the incoming commits (author, date, message) and the list of in-scope files that would change, with added/removed line counts. Out-of-scope files changed on the remote are listed separately as "will not be applied".
- Supports Skip (native Update entity behaviour) and Install. No progress percentage needed; `in_progress` while installing.

Install:
1. Run an outgoing sync first (7.3), so local work is committed and merged. If that hits a conflict, Install stops and points to the Repair issue.
2. Copy every in-scope file that will change into `/config/.git_sync/backups/<timestamp>/` (kept for the last 10 installs).
3. Update the working tree **for in-scope paths only** to the remote tip (write changed files, delete removed files), then move local `HEAD`/branch to the remote tip.
4. Run HA's configuration check (`homeassistant.check_config` equivalent) and report the result in a persistent notification.
5. Fire event `git_sync_installed` with the old/new SHA and the changed files.

No reload, no restart. The notification tells the user what to reload (automations, scripts, scenes, or restart if `configuration.yaml`/packages changed) and can offer action buttons that call the matching reload service only when pressed.

### 7.5 Conflicts (per-file resolution in HA)

When the three-way merge reports conflicts, Git Sync raises a fixable **Repair issue** "Git Sync: changes on both sides". Its repair flow:

1. Lists the conflicting files. For each file shows a compact summary of both sides (commit info, and a small unified diff of the conflicting hunks, truncated for size).
2. Per file, the user chooses **Keep Home Assistant version** or **Use remote version**. Non-conflicting files merge automatically as usual.
3. On submit: build the merge tree with those choices, commit, push. Files where "Use remote version" was chosen are applied to `/config` only on the next Install, like any other incoming change (keeps the "nothing changes without Install" rule).

While a conflict is open, outgoing commits keep accumulating locally but are not pushed; the issue updates if new conflicts appear.

### 7.6 Secret scan

Runs on every file about to be committed. Blocks the commit if it finds:
- Known token formats (GitHub `ghp_`/`github_pat_`, GitLab `glpat-`, AWS `AKIA…`, Slack `xox…`, private key headers, JWTs).
- Keys named like `password`, `api_key`, `token`, `secret`, `client_secret`, `access_token` whose value is a literal (not `!secret`, not a template, not empty).

A hit raises a Repair issue naming the file and line (value masked). The user fixes the file (moves the value to `secrets.yaml`) or adds that file/line to an allow list from the repair flow.

### 7.7 Entities and services

- `update.git_sync_<repo>` — incoming changes (7.4).
- `sensor.git_sync_<repo>_last_push` (timestamp), `sensor.git_sync_<repo>_last_fetch` (timestamp).
- `sensor.git_sync_<repo>_status` — enum: `in_sync`, `pushing`, `incoming`, `conflict`, `blocked_secret`, `error`.
- Services: `git_sync.sync_now` (outgoing + fetch), `git_sync.fetch`, `git_sync.restore_backup`.
- Events: `git_sync_pushed`, `git_sync_installed`.
- Diagnostics download (token redacted).

### 7.8 Tree building, manual git use, and restore (design calls)

- **Out-of-scope paths are never modified in commits.** Every commit's tree is built from its parent's tree with only in-scope entries replaced, added or removed. Remote changes to out-of-scope files are preserved in the branch and never written to disk. When the scope is widened in the options flow, newly in-scope files that differ from `HEAD` are listed and must be confirmed before they are committed as HA changes.
- **Manual git use is supported, not managed.** Git Sync re-reads `HEAD`, the branch ref and the index on every cycle (no cached state), takes git's `index.lock` while working, and skips the cycle (retrying later) if the lock is held. If the branch moved externally, the next cycle works from the new position. If the user switches branch manually, Git Sync pauses with status `error` and a Repair issue.
- **Restore after a failed config check.** The post-install notification offers "Restore previous version" (service `git_sync.restore_backup`, defaulting to the latest backup). Restoring writes the backed-up files to `/config`; it is a user action, and the result is treated as an HA change and pushed. Nothing is rolled back automatically.

### 7.9 Errors

Network/auth failures: status `error`, retry with backoff, Repair issue after repeated auth failures ("token expired or lacks permission"). Push rejected for other reasons (protected branch, force-pushed remote): status `error` + Repair issue; never force-push.

## 8. Project and distribution

- New public repository, working name **`ha-git-sync`**, integration domain `git_sync`, display name "Git Sync". MIT license.
- HACS custom repository first; submission to the HACS default list later.
- Tests: `pytest-homeassistant-custom-component`, using local bare repositories as remotes; CI on GitHub Actions (tests, hassfest, HACS validation).
- README: what it does, what it never touches, setup with a GitHub fine-grained token (contents read/write on one repo), migrating from a manual git setup, example automation that reloads on `git_sync_installed`.

## 9. Left to the builder

- Module layout, coordinator design, dulwich API specifics and the conflict-diff rendering in the repair flow.
- Exact secret-scan patterns and the allow-list storage format.
- Change detection details (as long as only in-scope paths are scanned and no event-loop blocking).
- Whether "reload" buttons in the post-install notification use actionable notifications or a repair-style flow.

## 10. First user

The author's instance: `/config` already a git repo with an SSH `origin` (`git@github.com:eaugum/HA-backup.git`) and a pattern-based `.gitignore`. Git Sync must adopt it without changing `origin`, using an HTTPS token configured in the integration.
