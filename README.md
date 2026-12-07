# Git Sync

A Home Assistant custom integration (HACS) that keeps your configuration folder (`/config`) and a remote git repository (GitHub, GitLab, Gitea, …) in sync, in both directions.

- **Home Assistant → remote.** Changes made in Home Assistant (UI edits to automations and scripts, YAML edits in an editor) are committed and pushed automatically.
- **Remote → Home Assistant.** New commits on the remote are fetched and shown as an **update entity**. Nothing is written to `/config` until you press **Install**, and Git Sync never reloads or restarts anything: it tells you what to reload, and fires an event you can automate.

Git Sync runs inside Home Assistant using [dulwich](https://www.dulwich.io/) (pure-Python git), so it works on every install type (OS, Supervised, Container, Core) and needs no `git` binary.

## Contents

- [What it never touches](#what-it-never-touches)
- [Installation](#installation)
- [Creating an access token](#creating-an-access-token)
- [Setup](#setup)
- [Scope and globs](#scope-and-globs)
- [How syncing works](#how-syncing-works)
- [Conflicts](#conflicts)
- [Secret scan and allow list](#secret-scan-and-allow-list)
- [Backups and restore](#backups-and-restore)
- [Migrating from a manual git setup](#migrating-from-a-manual-git-setup)
- [Manual git use](#manual-git-use)
- [Entities, actions and events](#entities-actions-and-events)
- [Example automation: reload after Install](#example-automation-reload-after-install)
- [Example automation: notify on a problem](#example-automation-notify-on-a-problem)
- [Limitations](#limitations)
- [Brand assets](#brand-assets)

## What it never touches

**The hard deny list.** These patterns are never committed, can't be overridden by configuration, and are never written by Install or Restore:

```text
secrets.yaml
**/secrets.yaml
.storage/**
.cloud/**
.git/**
*.db
*.db-*
*.log*
*.key
*.pem
id_*
.ssh/**
ssh/**
zigbee2mqtt/**
deps/**
tts/**
.cache/**
custom_components/**
.HA_VERSION
.git_sync/**
```

A pattern matches the path itself or any part of the path that starts at a folder boundary. For example, `*.db` also matches `some/folder/home.db`, and `custom_components/**` also matches `www/custom_components/x.js`. Any path with a `.git` segment (such as `esphome/.git/config`, or a bare `.git` file) is also denied.

**Denied files that were already tracked.** If the repository already tracks a file that matches the deny list, Git Sync removes it from the branch in its next commit. The file on disk stays where it is. Git Sync also raises a one-time warning in **Settings → System → Repairs** ("protected files were tracked in git"). The file is still in the repository's history. If it held secrets, rotate them, and rewrite the history if the file must be gone completely.

**Other guarantees:**

- `.storage/` (UI-managed dashboards, helpers, registries) is not synced.
- Nothing is reloaded or restarted, ever.
- Git Sync never force-pushes. If the remote refuses a push, Git Sync stops and raises a Repair issue.
- Git Sync never switches branches, and never rewrites your git remotes (`origin` stays as it is).
- Files outside the sync scope are never read for a commit and never written on Install. Remote changes to them stay in the branch, but are not written to disk.
- Symlinks are not followed and not synced.

## Installation

Git Sync is installed through HACS as a custom repository:

1. In HACS, open the menu (⋮) → **Custom repositories**.
2. Add `https://github.com/eaugum/ha-git-sync` with the type **Integration**.
3. Find **Git Sync** in HACS, download it, and restart Home Assistant.
4. Go to **Settings → Devices & services → Add integration → Git Sync**.

Home Assistant 2026.10.0 or newer is required. Only one Git Sync entry is possible, because it syncs the configuration folder's single repository.

## Creating an access token

Git Sync uses HTTPS with an access token. SSH keys aren't supported.

On GitHub, create a **fine-grained personal access token** (**Settings → Developer settings → Personal access tokens → Fine-grained tokens**):

- **Repository access:** *Only select repositories*, and pick the one repository you sync (for example `your-user/your-ha-config`).
- **Permissions → Repository permissions → Contents:** *Read and write*.
- Nothing else is needed.

Enter the token in the **Access token** field of the setup form. Don't put it (or a user name) in the URL: the setup form rejects URLs with credentials in them. The token is stored in the config entry, is never logged, and is redacted in diagnostics.

For GitLab, use a project or personal access token with `read_repository` and `write_repository`.

## Setup

The setup flow has four steps.

1. **Remote repository.**
   - **Remote URL:** the HTTPS URL, for example `https://github.com/your-user/your-ha-config.git`. Only `https://` is accepted.
   - **Branch:** the branch to sync (default `main`).
   - **Username:** leave this empty to use the host's convention (`x-access-token` for GitHub, `oauth2` for GitLab, and `git` for other hosts).
   - **Access token:** see above.

   Git Sync checks the credentials against the remote before you continue.
2. **Local repository.** This step shows what is in `/config`. If `/config/.git` exists, it is used as it is. It must be on the branch you chose: if another branch is checked out, or `HEAD` is detached, setup stops, because Git Sync never switches branches. If there is no repository, a new one is created when you confirm.
3. **What to sync.** Included paths, excluded paths, and the commit author's name and email (see [Scope and globs](#scope-and-globs)).
4. **Confirm the first sync.** You see which files will change on the branch, and which protected files will be removed from it.

**On the first sync, Home Assistant is the source of truth.** The files on disk are what runs, so:

- **The remote branch is empty:** the in-scope files are committed and pushed. If the local repository already has commits, they are **not** pushed: the current in-scope files are pushed as a single first commit (with no parents), and the earlier local history stays local only, under the ref `refs/git_sync/pre-adopt`. Old commits may hold files or passwords that the secret scan never saw, because the scan only reads the files that are about to be committed. Files the old history tracked outside Git Sync's scope stay on disk but are no longer tracked by git after this step; they remain in `refs/git_sync/pre-adopt`.
- **The remote shares history with the local repository:** this is a normal sync. Uncommitted in-scope changes are committed as Home Assistant changes and pushed. If the remote is ahead, the remote's changes are offered through the update entity.
- **The remote has commits, but no shared history** (a new local repository, or unrelated histories): the local branch is pointed at the remote tip, and the in-scope files on disk are committed on top and pushed. In-scope files that exist only on the remote are deleted in that commit. The remote's earlier content stays in its history. Any earlier local history is kept under the ref `refs/git_sync/pre-adopt`.

`refs/git_sync/pre-adopt` is never overwritten. If it already points at another commit (from an earlier setup), the history is kept as `refs/git_sync/pre-adopt-<UTC timestamp>` instead, for example `refs/git_sync/pre-adopt-20261205101500`.

Setup never changes the files in `/config`. Only the git repository's commits and refs are updated.

### Options

After setup, **Configure** on the integration lets you change the scope, the commit author, and:

| Option | Default | Meaning |
|---|---|---|
| Push delay after the last change | 60 s | How long to wait after the last detected change before committing and pushing. |
| Fallback scan interval | 300 s | How often to run a full sync, in case polling missed a change. |
| Fetch interval | 600 s | How often to check the remote for new commits. |
| Scan for secrets before committing | on | Turning it off needs an explicit confirmation. |

If you widen the scope and newly included files differ from the last commit, you see the list and must confirm before they're committed. To change the URL, the branch or the token, use **Reconfigure**. When the host changes, you must enter the token again, because the stored token is never sent to a different host.

## Scope and globs

A file is synced only when all of these are true:

1. It matches an **included** glob.
2. It doesn't match an **excluded** glob.
3. It isn't ignored by the repository's `.gitignore` files.
4. It doesn't match the [hard deny list](#what-it-never-touches).

The default included paths are:

```text
*.yaml
packages/**
themes/**
blueprints/**
esphome/*.yaml
```

Globs are relative to `/config` and **anchored at its root**:

- `*` matches within a single folder. `*.yaml` matches `configuration.yaml`, but not `packages/lights.yaml`.
- `**` matches any depth. `packages/**` matches every file below `packages/`.
- `?` and `[abc]` work as usual. Hidden files (names starting with `.`) are matched like any other file.
- There is no "match anywhere" form. To match YAML files at any depth, use `**/*.yaml`.

Only the folders a glob can reach are scanned, so large folders such as `www/` or a multi-gigabyte database never slow Git Sync down.

## How syncing works

**Outgoing (Home Assistant → remote).** Git Sync checks the modification time and size of the in-scope files every 15 seconds. When something changes, it waits for the push delay, then:

1. Scans the changed files for secrets (see below). If it finds one, it stops and nothing is committed.
2. Commits them as `Home Assistant: <n> files changed`, with the files listed in the commit body.
3. Fetches the remote branch.
4. If the remote hasn't moved, it pushes.
5. If the remote has new commits, it merges the two **in the git object store only** (the files in `/config` don't change) and pushes the merge. The remote changes still wait for Install. If the same lines changed on both sides, it raises a [conflict](#conflicts) and pushes nothing.

So the remote branch always holds Home Assistant's latest state, except while a conflict is open.

**Incoming (remote → Home Assistant).** Git Sync fetches every fetch interval, and also as part of every outgoing sync. New commits appear on the update entity, with release notes that list the commits (up to 50) and the in-scope files that would change, with line counts. Out-of-scope files changed on the remote are listed separately as not applied.

**Install** (the update entity's Install button):

1. Runs an outgoing sync first, so local work is committed and merged. If there is an open conflict or a suspected secret, Install stops and points you to Repairs.
2. Backs up every in-scope file it is about to change (see [Backups and restore](#backups-and-restore)).
3. Writes and deletes the changed in-scope files, and moves the branch to the remote tip.
4. Runs Home Assistant's configuration check, and shows the result in a notification. The notification also lists what to reload (for example `automation.reload` for `automations.yaml`, or a restart for `configuration.yaml` and `packages/`).
5. Fires the `git_sync_installed` event.

If the configuration check fails, a Repair issue offers to restore the files from the backup.

**Manual git use** is supported but not managed: see [Manual git use](#manual-git-use).

**Network errors** set the status to `error` and slow fetching down (up to once an hour) until the remote answers again. After three authentication failures in a row, a Repair issue tells you the token has probably expired.

## Conflicts

A conflict happens when Home Assistant and the remote both changed the same lines of a file. Git Sync then raises a fixable Repair issue, **"Git Sync: changes on both sides"**, and pushes nothing until it is resolved. Local commits keep piling up meanwhile.

The repair flow lists the conflicting files and walks through them one at a time. Each file shows both commits and a diff from the Home Assistant version to the remote version. For each file you choose **Keep Home Assistant version** or **Use remote version**. Files changed on only one side merge on their own. When you have chosen for every file, the merge is committed and pushed.

Choosing **Use remote version** doesn't change `/config` straight away. That file arrives on the next Install, like any other incoming change. If the remote moves while you are choosing, nothing is pushed, and the flow asks you to choose again.

## Secret scan and allow list

Before every commit, Git Sync scans the files about to be committed. It looks for:

- **Known token formats, in any file:** GitHub (`ghp_…`, `github_pat_…`), GitLab (`glpat-…`), AWS access keys (`AKIA…`), Slack (`xox…`), private-key headers (`-----BEGIN … PRIVATE KEY-----`) and JWTs.
- **Literal secret values in YAML files** (`.yaml`, `.yml`): `key: value` lines where the key is `password`, `passwd`, `api_key`, `apikey`, `token`, `secret`, `client_secret` or `access_token`, or ends in `_` plus one of these (for example `wifi_password`), and the value is a literal. Values that use `!secret`, `!env_var`, `!input` or a template (`{{ … }}`, `{% … %}`), and empty values, are fine.

If it finds something, nothing is committed or pushed. The status sensor shows `blocked_secret`, and a fixable Repair issue names the file, the line and the kind of secret. The value itself is masked (for example `ab…(24)`). In the repair flow you can:

- **Fix it.** Move the value to `secrets.yaml`, reference it with `!secret`, and choose *I moved the value to secrets.yaml, check again*.
- **Allow it.** Choose *These are not secrets: allow them* and pick the findings. An allowed finding is tied to that exact line in that file. If the line changes, it is scanned again.

The allow list is stored in Home Assistant's storage, not in the repository. You can turn the scan off in the options, but that needs an explicit confirmation.

## Backups and restore

Before Install changes any file, Git Sync copies every in-scope file it is about to change into `/config/.git_sync/backups/<timestamp>/`. Files that didn't exist yet are recorded as new, so a restore deletes them. Timestamps are in UTC (for example `20261205-101500`). The last 10 backups are kept. `.git_sync/` is on the deny list, so backups are never committed.

To restore:

- **After a failed configuration check,** use the Repair issue *"configuration check failed after install"*. It restores the backup of that install.
- **At any time,** call the `git_sync.restore_backup` action. It restores the latest backup, or the one named in `backup`.

A restore writes the backed-up files back to `/config`. The restored files are Home Assistant changes, so they are committed and pushed straight away. Nothing is ever rolled back automatically.

A restore is refused as a whole if any of the backup's files has local changes that aren't committed yet (for example an edit made during the push delay, or one blocked by a suspected secret), because the restore would overwrite them. Let Git Sync commit the edit first, then restore.

## Migrating from a manual git setup

If you already keep `/config` in git by hand (for example with an SSH remote and a terminal add-on), Git Sync adopts that repository:

- The existing `/config/.git` is used as it is. Git Sync passes its own HTTPS URL and token on each operation, and **doesn't change `origin`** or any other remote. So `git push` and `git pull` over SSH keep working from the terminal.
- Your `.gitignore` files are honoured.
- The repository must be on the branch you configure. Git Sync never switches branches.
- If the repository tracks files that are on the deny list (for example an old `secrets.yaml` or a database), they are removed from the branch and you get a one-time warning. See [What it never touches](#what-it-never-touches).
- **A nested `esphome/.git`** (ESPHome's own repository) is handled. Everything below a `.git` folder is denied, so its contents are never synced. If your repository records `esphome` as a gitlink (an embedded repository or a submodule), Git Sync leaves that entry and the files under it alone. Otherwise the default `esphome/*.yaml` glob syncs your device files.
- If you keep pushing by hand as well, that is fine: Git Sync works from whatever position the branch has on its next cycle.

A typical migration: install Git Sync, enter the HTTPS URL of the same repository and a fine-grained token, check that the branch matches, review the first-sync summary, and confirm.

## Manual git use

You can keep using git in a terminal next to Git Sync. Git Sync re-reads `HEAD`, the branch and the index on every cycle, but it doesn't manage what you do by hand:

- **Commits you make by hand are pushed without a secret scan.** The scan only reads the files Git Sync itself is about to commit. If you commit by hand, Git Sync pushes your commits on its next cycle as they are. Check them for secrets yourself.
- **Install replaces the index.** After writing the files, Install sets git's index to the new branch tip. Anything you staged by hand (`git add`) is dropped from the index; your files on disk stay as they are.
- **Out-of-scope remote changes aren't on disk.** Install writes only in-scope files, so a remote change to an out-of-scope file is in the branch and the index, but not in `/config`. `git status` shows such files as modified. A manual `git commit -a` then commits the old content on disk, which reverts those remote changes.
- **The index lock.** Git Sync holds git's `.git/index.lock` only while it commits or installs (not while it talks to the remote), and skips the cycle if another process holds the lock. If the lock stays for more than 10 minutes, the status sensor shows `error` and a Repair issue appears. Git leaves the file behind when a command crashes or is interrupted: if no git command is running, delete `/config/.git/index.lock`.
- **Branches.** If you check out a different branch, Git Sync stops syncing (the status sensor shows `error`, and a Repair issue appears) until you check out the configured branch again. This is not the same as the **Paused** switch, which stays off.

## Entities, actions and events

The entity IDs below assume a repository named `your-ha-config`. The middle part of each ID comes from the last part of the repository URL.

| Entity | Description |
|---|---|
| `update.git_sync_your_ha_config` | Incoming changes. `installed_version` and `latest_version` are short commit SHAs. Supports Install and Skip, with release notes. |
| `sensor.git_sync_your_ha_config_status` | `in_sync`, `pushing`, `incoming`, `conflict`, `blocked_secret`, `error` or `paused`. `paused` wins over all the others. |
| `sensor.git_sync_your_ha_config_last_push` | When Git Sync last pushed (a timestamp). Kept across restarts. |
| `sensor.git_sync_your_ha_config_last_fetch` | When the remote last answered (a timestamp). Kept across restarts. |

**Switch:**

| Entity | Description |
|---|---|
| `switch.git_sync_your_ha_config_paused` | **Paused.** A configuration entity that stops all syncing while it is on. |

While paused, Git Sync does not commit, fetch, push, install, resolve a conflict or restore a backup, and makes no network call. The read-only state refresh continues, so the sensors keep showing the current state of the local repository. The **Sync now** and **Fetch now** buttons, the `git_sync.sync_now`, `git_sync.fetch` and `git_sync.restore_backup` actions, **Install**, the repair flows and **Reconfigure** all refuse with "Git Sync is paused".

When you turn the switch off, Git Sync syncs at once and starts the fetch timer again. The pause is kept across restarts, so an entry you paused stays paused until you turn the switch off.

**Buttons:**

| Entity | Description |
|---|---|
| `button.git_sync_your_ha_config_sync_now` | **Sync now.** Same as the `git_sync.sync_now` action. |
| `button.git_sync_your_ha_config_fetch_now` | **Fetch now.** Same as the `git_sync.fetch` action. |

**Sensors:**

| Entity | Description |
|---|---|
| `sensor.git_sync_your_ha_config_incoming_commits` | **Incoming commits.** The number of remote commits waiting for Install. The `files` attribute lists the in-scope files they change (up to 50). |
| `sensor.git_sync_your_ha_config_pending_changes` | **Pending changes.** The number of in-scope files changed in Home Assistant that are not committed yet. The `files` attribute lists them (up to 50). |
| `sensor.git_sync_your_ha_config_conflicts` | **Conflicts.** The number of conflicting files, with the paths in the `files` attribute (up to 50). |
| `sensor.git_sync_your_ha_config_secret_findings` | **Secret findings.** The number of suspected secrets that block a commit. The `files` attribute lists the files (up to 50), never the values. |
| `sensor.git_sync_your_ha_config_next_push` | **Next push.** When the pending changes will be committed and pushed (a timestamp). |

Diagnostic sensors (listed under Diagnostic on the device page):

| Entity | Description |
|---|---|
| `sensor.git_sync_your_ha_config_last_error` | **Last error.** The state is the last error text, cut to 255 characters. The full text is in the `message` attribute. |
| `sensor.git_sync_your_ha_config_local_commit` | **Local commit.** The commit that the local branch points at. |
| `sensor.git_sync_your_ha_config_remote_commit` | **Remote commit.** The commit that the remote branch pointed at on the last fetch. |

**Binary sensor:**

| Entity | Description |
|---|---|
| `binary_sensor.git_sync_your_ha_config_problem` | **Problem.** On when the status is `conflict`, `blocked_secret` or `error`. Off in every other state, and off while paused. |

**Numbers:**

| Entity | Description |
|---|---|
| `number.git_sync_your_ha_config_debounce` | **Debounce** (push delay after the last change): 10 to 3600 s, in steps of 10 s. |
| `number.git_sync_your_ha_config_fetch_interval` | **Fetch interval:** 60 to 86400 s, in steps of 60 s. |

These two are the same settings as **Push delay after the last change** and **Fetch interval** in the [options](#options). A new value takes effect at once, with no reload of the integration.

**Actions:**

| Action | Fields | What it does |
|---|---|---|
| `git_sync.sync_now` | `config_entry_id` (optional) | Commits the local in-scope changes, fetches, merges if both sides changed, and pushes. |
| `git_sync.fetch` | `config_entry_id` (optional) | Fetches the remote branch so the update entity shows incoming changes. Installs nothing. |
| `git_sync.restore_backup` | `config_entry_id` (optional), `backup` (optional) | Restores an install backup (the latest by default), then syncs it. |

**Events:**

| Event | Data |
|---|---|
| `git_sync_pushed` | `entry_id`, `sha` (the pushed commit), `files` (the changed paths) |
| `git_sync_installed` | `entry_id`, `old_sha`, `new_sha`, `files` (the in-scope paths that Install changed) |

You can also download **diagnostics** from the integration page. They include whether Git Sync is paused and the number of pending and incoming changes. The token, username and author details are redacted, and suspected secrets appear by file and line only.

## Example automation: reload after Install

Git Sync never reloads anything itself. This automation reloads automations after an Install that changed `automations.yaml`:

```yaml
alias: Reload automations after Git Sync install
triggers:
  - trigger: event
    event_type: git_sync_installed
conditions:
  - condition: template
    value_template: "{{ 'automations.yaml' in trigger.event.data.files }}"
actions:
  - action: automation.reload
mode: queued
```

The same pattern works for `scripts.yaml` (`script.reload`) and `scenes.yaml` (`scene.reload`).

## Example automation: notify on a problem

The **Problem** binary sensor turns on for a conflict, a suspected secret or an error. This automation sends a notification when that happens. Replace `<name>` with the middle part of your entity IDs:

```yaml
alias: Notify when Git Sync has a problem
triggers:
  - trigger: state
    entity_id: binary_sensor.git_sync_<name>_problem
    to: "on"
actions:
  - action: notify.notify
    data:
      title: Git Sync needs attention
      message: >-
        Status: {{ states('sensor.git_sync_<name>_status') }}.
        {{ states('sensor.git_sync_<name>_last_error') }}
mode: single
```

## Limitations

- **`.storage/` isn't synced.** UI-managed dashboards, helpers and registries stay out of git.
- **No automatic reload or restart** after Install. Use the event (see above).
- **HTTPS with a token only.** SSH keys aren't supported.
- **No host-specific features.** Git Sync doesn't open pull requests or call GitHub's API.
- **No submodules, Git LFS, multiple remotes or multiple branches** per entry, and only one entry.
- **No git client UI.** There is no history browser and no arbitrary diffs.
- **File↔folder swaps.** Suppose one side turns a file into a folder of the same name, or the reverse (for example `packages/lights.yaml` becomes `packages/lights.yaml/on.yaml`).
  - If the other side also changed that path, the file and everything under it are reported as a conflict, even if the edits don't overlap.
  - Any incoming swap, even one where Home Assistant changed nothing, makes Install fail as a whole: nothing is written, including the other files in the same update. Make the swap on disk by hand and let Git Sync commit it; the next Install then goes through.
- **The secret scan has blind spots.** Key-based detection covers `key: value` lines in YAML files only. It doesn't see flow-style YAML (`{password: hunter2}`) or values in JSON files. The token formats are found in any file.
- **Backups hold only the files that Install changed.** They are not a full backup of `/config`. Use Home Assistant's own backups for that.
- **Backups follow the current scope.** If you narrow the scope after an install, restoring that install's backup is refused when any of its files is now out of scope. Nothing is restored in that case.
- **Only the last 10 install backups are kept**, and they live inside `/config/.git_sync/`. Resolving a conflict creates no backup, because it doesn't change `/config`.
- **Only the executable bit is kept** for file modes. Symlinks are never synced.

## Brand assets

The integration ships its own icon in `custom_components/git_sync/brand/`, which Home Assistant 2026.3 and later shows directly.

## License

MIT. See [LICENSE](LICENSE).
