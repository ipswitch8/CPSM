# CPSM — Cross-Platform Session Manager

A desktop GUI for managing SSH and tmux sessions across many remote hosts, and
for launching Claude Code against projects on those hosts. One YAML file
describes your connections; CPSM gives you a searchable session list,
multi-monitor layouts, SSH key management with identity pinning, and discovery
of sessions that are already running. Linux is the primary platform; Windows
works via `itmux` or `PSMUX`.

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)

---

## Quick Start

### Install (Linux x86_64)

Download `CPSM-<version>-x86_64.AppImage` and `install.sh` from the
[**Releases page**](https://github.com/ipswitch8/CPSM/releases/latest), then:

```bash
chmod +x CPSM-0.3.0-x86_64.AppImage

# Run it directly — nothing is installed, no dependencies are resolved for you
./CPSM-0.3.0-x86_64.AppImage

# Or install properly: menu entry, PATH symlink, missing packages pulled in
./install.sh CPSM-0.3.0-x86_64.AppImage          # this user only
sudo ./install.sh CPSM-0.3.0-x86_64.AppImage     # every user on the machine
```

Prefer your distro's package manager? Each release also ships a `.deb` and an
`.rpm` (see [Linux packages](#linux-packages)).

The first launch shows a Welcome dialog: **Open** an existing `.cpsm.yaml`,
**Import** a legacy `~/.claude-projects.yaml`, or start with an **Empty**
config.

**File → Import** on a config that already has content never overwrites it:
it opens a merge dialog (Add / Update / Skip per connection). Update takes only
what the legacy format owns (name, host, user, sudo user, project folder,
Claude options); folders, auth method, keys, groups, layouts and settings are
kept. A row that differs only in kept fields (such as its folder) defaults
to Skip. Cancel changes nothing.

Legacy entries and groups that cannot be imported are listed, with the reason,
after a first-run import or **File → Import** (the window lists the first 200)
and in the `cpsm import` JSON output.

- An entry needs a `name`. A number, boolean or date given as `name` or `group`
  is read as text (`2024`, `true`).
- An entry is skipped if `name` or `group` is anything else, such as a list or
  mapping, or if `host`, `ssh_user`, `sudo_user`, `project_folder` or
  `claude_options` is given as anything but text. These five and `group` may be
  left out or null. Text holding a lone surrogate (such as `\ud800`) is not
  accepted: the entry is skipped.
- An entry is skipped if `host`, `ssh_user` or `sudo_user` starts with `-`, or
  its name has too few letters or digits to make an id from.
- A group whose name cannot make an id is skipped; its entries are still
  imported.
- Other keys of an entry are not imported, whatever their value; `cpsm import`
  reports each as a warning.
- The import stops, naming the part at fault, if the file is neither empty nor a
  mapping, `projects` is not a list, `defaults` is not a mapping, or
  `defaults.claude_options` or `defaults.ssh_options` is not valid text. `projects`,
  `defaults` and the two options may be left out or null.

`cpsm import <legacy.yaml> -o <out.yaml>` refuses to replace an existing file
without `--force`. With `--force`, a file that cannot be loaded is first copied
to `<name>.<timestamp>.bak` beside it and the path is printed; if that copy
fails, nothing is overwritten.

### Run from source

```bash
git clone https://github.com/ipswitch8/CPSM.git
cd CPSM
python -m venv .venv
source .venv/bin/activate                    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
python -m cpsm
```

Requires Python 3.11+. On Linux you also need `libsecret-1-0` and `libssl3`
from your distribution.

---

## Table of contents

- [Installing](#installing)
- [Configuration file](#configuration-file)
- [Launch profiles](#launch-profiles)
- [Claude Code Remote Control](#claude-code-remote-control)
- [Groups and layouts](#groups-and-layouts)
- [Folders](#folders)
- [GUI tour](#gui-tour)
- [SSH key management](#ssh-key-management)
- [Session discovery and adoption](#session-discovery-and-adoption)
- [Cross-platform notes](#cross-platform-notes)
- [Building from source](#building-from-source)
- [Configuration paths and env vars](#configuration-paths-and-env-vars)
- [Contributing](#contributing)
- [License](#license)

---

## Installing

| Method | Audience | Command |
|---|---|---|
| **AppImage** (recommended) | Linux end users | `./CPSM-0.3.0-x86_64.AppImage` |
| **`install.sh`** | Linux end users wanting menu integration + deps | `./install.sh CPSM-0.3.0-x86_64.AppImage` |
| **`.deb` / `.rpm`** | Debian, Ubuntu, Fedora, RHEL-family | `sudo apt install ./cpsm_0.3.0_amd64.deb` or `sudo dnf install ./cpsm-0.3.0-1.x86_64.rpm` |
| **pip / source** | Developers, packagers | `pip install -e ".[dev]"` |
| **PyInstaller bundle** | Packagers building installers | `pyinstaller --noconfirm packaging/cpsm.spec` |

`install.sh` autodetects the package manager (apt, dnf/yum, pacman, zypper,
apk) and installs `tmux`, `sshpass`, `openssh-client`, plus a terminal emulator
if none is found. It is idempotent — re-running upgrades the AppImage in place.
A system-wide install also removes a shadowing per-user install, which is what
otherwise makes a successful upgrade appear to do nothing.

### Linux packages

Download `cpsm_<version>_amd64.deb` or `cpsm-<version>-1.x86_64.rpm` from the
[Releases page](https://github.com/ipswitch8/CPSM/releases/latest), then:

```bash
sudo apt install ./cpsm_0.3.0_amd64.deb          # Debian, Ubuntu
sudo dnf install ./cpsm-0.3.0-1.x86_64.rpm       # Fedora, RHEL and relatives

sudo apt remove cpsm                             # uninstall (Debian, Ubuntu)
sudo dnf remove cpsm                             # uninstall (Fedora, RHEL)
```

The package manager pulls in the Qt and xcb libraries CPSM needs. It installs
the app under `/opt/cpsm`, with `/usr/bin/cpsm`, a menu entry and an icon. It
does not install `tmux` or `ssh`; add those yourself if they are missing. Your
`~/.cpsm.yaml` is never touched, including on removal.

**Combining installs.** Use one method per machine. A system-wide
`install.sh` also uses `/opt/cpsm`, the package's directory, and puts `cpsm` in
`/usr/local/bin`, which comes before `/usr/bin` on `PATH` and so shadows the
package's `/usr/bin/cpsm`. A per-user `install.sh` puts it in `~/.local/bin`,
which usually comes first of all. Remove the `install.sh` copy first (its
`cpsm` symlink and its `cpsm` directory under `/opt` or `~/.local/opt`), then
install the package, or remove the package with `apt remove` or `dnf remove`
before using `install.sh`. `command -v cpsm` shows which copy you are running.
An AppImage you run by hand is unaffected.

Register the freedesktop launcher (only needed if you ran the AppImage
manually rather than via `install.sh`): the Welcome dialog prompts on first
run, or you can do it from **Tools → Settings**.

---

## Configuration file

CPSM uses a single YAML file (default: `~/.cpsm.yaml`) validated by Pydantic
v2. Every change in the GUI auto-saves — there is no Save button. Comments
and key order survive round-trip saves.

Top-level keys:

```yaml
schema_version: 1
settings:                  # global preferences
ssh_keys:        []        # SSH key registry (see SSH key management)
connections:     []        # individual hosts/sessions
groups:          []        # named bundles of connections (each owns a layout)
launch_templates:[]        # custom `bash` snippets for profile=custom
```

Every id must match `^[a-z0-9][a-z0-9-]{1,62}$`. A connection's `host`, `user`
and `sudo_user` may not start with `-`.

If the file exists but cannot be loaded, CPSM does not treat this as a first
run. It shows the problems and offers **Quit** (the default, so you can correct
the file) or **Back up and start fresh**, which copies it to
`<name>.<timestamp>.bak` beside it before opening the Welcome dialog.
The problem list (also printed by the CLI and written to the log) says where
each problem is (an item by its id and name, and the field, where the problem is
in one) and which rule was broken. For a file that does not parse, it gives the
line and column where they are known. It repeats no other value from the file,
and shows a key that is not text as `<mapping>`, `<list>` or `<key>`. Key names
that are text are shown as written (escaped, and cut to 80 characters), so a
typo such as `{password:VALUE}` shows `VALUE` as part of a key name.

### `settings` block

| Key | Default | Notes |
|---|---|---|
| `default_multiplexer` | `auto` | `tmux` / `itmux` / `psmux` / `auto` |
| `default_terminal` | `auto` | `gnome-terminal`, `konsole`, `alacritty`, `kitty`, `xterm`, `wezterm`, `wt` |
| `ssh_binary` | `auto` | `openssh` or `plink` |
| `default_claude_options` | `--resume` | Appended to every `claude` invocation |
| `default_ssh_options` | `-o ConnectTimeout=10 -o ServerAliveInterval=30` | Appended after CPSM's own flags. Setting `IdentitiesOnly` here overrides CPSM's default pin — see [SSH identity pinning](#ssh-identity-pinning) |
| `known_hosts_strict` | `true` | When `false`, accepts unknown host keys |
| `status_poll_interval_ms` | `3000` | How often the GUI polls tmux for status |
| `layout_conflict_default` | `move` | `move` / `keep` / `error` when re-launching with a different layout |
| `layout_preserve_on_remove` | `true` | Removing a pane leaves an empty placeholder so neighbors don't shift |
| `log_level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `session_memory_max_mb` | unset (about 40% of RAM) | Memory cap of each session, at least 256. Linux with systemd user scopes |
| `session_swap_max_mb` | unset (a third of the memory cap, at most 2048) | Swap cap of each session; `0` allows none |

All of these are editable from **Tools → Settings**.

**Older builds:** CPSM rejects settings it does not know. A config that sets
`session_memory_max_mb` or `session_swap_max_mb` does not load in a build from
before these two keys existed. Unset keys are never written, so a config that
leaves both automatic stays loadable everywhere.

### Session isolation on Linux

On Linux with systemd user sessions, one runaway session cannot take the others
down with it:

- Every session runs in its own `cpsm-session-<id>-….scope` inside
  `cpsm.slice`. `systemctl --user status 'cpsm-session-*'` lists them.
- New sessions live on CPSM's own tmux server, run as the user service
  `cpsm-tmux-cpsm`, so closing or killing the GUI leaves them running. To
  attach by hand: `tmux -L cpsm ls`, then `tmux -L cpsm attach -t =<session>:`.
- Sessions that were already running on your default tmux socket when you
  upgraded stay there until they end. CPSM still lists, attaches, reconnects
  and stops them, and never restarts that server. Attach to them with plain
  `tmux attach`.
- If systemd cannot start a scope, a banner says **Sessions are not isolated:
  one runaway session can take down all of them.** and sessions launch as
  before.
- On a `claude-remote` host, `claude` gets a scope of its own when that host's
  `systemd-run --user` works and `claude` is an executable (not a shell
  function or alias). Otherwise it runs as before. No memory caps are set there.
- `$VAR` in a remote `project_folder` is not expanded; a leading `~` still is.

#### Sessions run as another user (`sudo_user`, `claude-local`)

For the session to be held and capped by the *target* user's own service
manager, enable lingering for that user once, yourself:

```bash
sudo loginctl enable-linger <sudo_user>
```

CPSM never does this for you, and needs no sudo rule beyond the one that already
lets you run that user's login shell (`<shell> -c …`, as `sudo -i` does). One
limit: a sudo rule pinned to particular arguments after `-c` refuses the
lingered form. The pane then shows sudo's error and there is no automatic
fallback; widen the rule or disable lingering for that user. If that user's
manager is running but refuses the scope, the fallback below runs sudo a second
time, which asks for a password again only where sudo caches no credentials.
Without lingering (or if that user's
manager is not running or refuses a scope, or their login shell is not a POSIX
shell) the session runs through `sudo -i` as before, the pane says why, and its
tile and tooltip show **charged to the launching user**: it then counts against
your own caps, not theirs.

In the target user's manager, CPSM sets the per-session caps but does not write
a `cpsm.slice` there. It sees OOM kills in such a session only through the
scope's counters while the scope lives, and the launcher's exit status; it
cannot read that user's journal.

The lingered form passes on only what `sudo -i` passes on by default (`DISPLAY`,
`PATH`, `TERM`, locale, time zone and the other usual `env_keep` names), even
where sudoers has `Defaults !env_reset`. A variable that your sudoers adds to
`env_keep` itself reaches the session through `sudo -i`, but not through the
lingered form.

### Memory limits on Linux

- Every session runs in its own capped systemd scope. New caps apply to the
  next launch, not to running sessions.
- All sessions together are capped by `cpsm.slice` (about 65% of RAM), which
  CPSM writes to `~/.config/systemd/user/`. Edit that file and CPSM leaves it
  alone from then on, and says so.
- A tile shows **Killed for memory** after the OOM killer acted in a session,
  until the connection is launched again or you choose **Clear memory
  warning** from its context menu. CPSM keeps this in memory only: restart it
  and the warning of an ended session is gone, while a session that is still
  running and has had an OOM kill shows it again, even if you had cleared it.
- When `claude` itself is what was killed, the `claude-local` and
  `claude-remote` launchers exit instead of offering to reconnect. For a
  remote session without a readable counter, any SIGKILL of claude (exit 137)
  is taken for an OOM kill.
- A session found outside its scope is flagged amber, like a dropped
  connection.
- Sessions started before the upgrade, and still running, keep their normal
  status and show **not isolated (started before upgrade)** (`ⓘ` in the
  sidebar) until they are next launched afresh. They are not interrupted.

---

## Launch profiles

Each connection has a `launch_profile` that selects how it starts. The
Connection editor in the GUI shows only the fields valid for the chosen
profile.

In the built-in profiles, a `project_folder` may start with `~` or `~/` (the
home of the account the session runs as). `$VAR` is not expanded. If the folder
cannot be entered, the launch stops with a message naming it.

### `claude-remote` — Claude Code over SSH

```yaml
- id: api-service
  launch_profile: claude-remote
  host: 192.168.1.10
  user: ubuntu
  port: 22                         # default 22
  project_folder: /srv/api-service
  claude_options: "--resume"
  identity_file_ref: prod-key      # references ssh_keys[].id
  auth_method: ask                 # ask | key | password
  sudo_user: appuser               # optional `su` step on the remote
  jump_host: bastion@10.0.0.1      # optional, up to 4 hops
  keepalive_interval_s: 30
  connection_timeout_s: 10
  pre_commands:  ["nvm use 20"]
  post_commands: []
  env: { LANG: "C.UTF-8" }
  auto_reconnect: true
  auto_reconnect_on_clean_exit: false
  reconnect_backoff_ms: [1000, 3000, 10000, 30000]
  reconnect_max_attempts: 0        # 0 = unlimited
  tags: [prod]
  notes: "Pinned to Node 20 LTS"
```

### `claude-local` — Claude Code on this machine

```yaml
- id: my-project
  launch_profile: claude-local
  project_folder: /home/me/code/my-project
  claude_options: "--resume"
  sudo_user: appuser               # optional: run claude as another local user
```

See [Sessions run as another user](#sessions-run-as-another-user-sudo_user-claude-local)
for lingering.

### `ssh-shell` — Plain interactive SSH

```yaml
- id: bastion
  launch_profile: ssh-shell
  host: bastion.example.net
  user: ops
  identity_file_ref: ops-key
  project_folder: /srv/ops          # optional: cd here on connect
```

### `local-shell` — Local terminal at a directory

```yaml
- id: home
  launch_profile: local-shell
  project_folder: /home/me
```

### `custom` — Anything else, via a launch template

```yaml
launch_templates:
  - id: db-shell
    description: "Connect to the production read replica"
    bash: |
      ssh -t {{ user }}@{{ host }} 'psql -U {{ env.PGUSER }} -d {{ env.PGDATABASE }}'

connections:
  - id: prod-db
    launch_profile: custom
    custom_template_id: db-shell
    user: dba
    host: db-replica.internal
    env: { PGUSER: dba, PGDATABASE: app }
```

The template body is rendered with the connection's fields as context.
Manage templates in **Tools → Launcher Templates**.

---

## Claude Code Remote Control

Available on the two Claude profiles (`claude-remote`, `claude-local`).
When enabled, the launch appends `--remote-control <name>` so the running
Claude session becomes drivable from **claude.ai** and the phone app —
no SSH tunnel needed once the session is registered. Requires Claude Code
**v2.1.51+** on the target box.

### How it works at runtime

The remote (or local) Claude process keeps its own outbound HTTPS
connection to the Anthropic API and polls for instructions. CPSM's job is
limited to:

1. Append the `--remote-control <name>` flag at launch.
2. Walk you through the one-time `/login` OAuth bootstrap.

After bootstrap, neither CPSM nor your workstation are in the data path —
your phone reaches each remote Claude directly via Anthropic's relay.

### Per-connection settings

Edit any `claude-remote` or `claude-local` connection. Under **Claude
Options** you'll see:

- **Enable** — checkbox; flips on `--remote-control`.
- **Set up auth…** — opens a guided wizard for the one-time `/login`.

Under **Advanced**:

- **Remote Control Name** — optional override for the label shown in your
  claude.ai session list. Blank = use the connection's `name` (or `id`).
  Only alphanumerics, `-`, `_`, `.` (no whitespace) — the value is
  rendered into the launcher's argv as a single token.

The corresponding YAML fields:

```yaml
- id: api-service
  launch_profile: claude-remote
  host: 192.168.1.10
  user: ubuntu
  project_folder: /srv/api-service
  claude_options: "--resume"
  remote_control_enabled: true
  remote_control_name: web-server-1     # optional; defaults to "name"
```

### One-time OAuth bootstrap (the wizard)

Remote Control needs a full **`/login`** session against claude.ai — API
keys and `setup-token` tokens do **not** work. Pressing **Set up auth…**
opens a wizard that:

1. **Pre-flight checks**, via SSH:
   - `uname -s` — aborts if the target is macOS (Keychain is inaccessible
     from non-GUI SSH sessions; run `/login` locally on a Mac instead).
   - `claude --version` — aborts if < 2.1.51.
   - `printenv ANTHROPIC_API_KEY` — warns if set (it must be unset for
     OAuth to take over).
2. **Opens an auth terminal** SSHed into the target with
   `-L <port>:localhost:<port>` (default `8080`; change if `/login`
   prints a different port). You then run, manually, inside that
   terminal:

   ```bash
   unset ANTHROPIC_API_KEY                # only if the warning fired
   claude
   /login                                 # choose the claude.ai option
   ```

   Paste the printed `http://localhost:<port>/...` URL into your local
   browser. The callback tunnels back to the remote listener and `/login`
   completes.
3. **Polls** the remote for `~/.claude/.credentials.json` every 3 s. When
   the file appears, the wizard advances and CPSM flips
   `remote_control_enabled: true` on the connection.

### Caveats

- **Linux remotes only.** macOS targets cannot be auth'd over SSH; the
  wizard refuses to proceed.
- **Tmux survival is automatic** — CPSM launches everything inside tmux
  so the registered session outlives the SSH connection that spawned it.
- **No new credential surface for CPSM.** The OAuth token lives in
  `~/.claude/.credentials.json` on the target box, owned and refreshed
  by `claude` itself. CPSM never sees it.
- **Anyone signed into your Claude account can drive the session**
  through claude.ai once it's registered. Don't enable RC on a target
  you wouldn't hand the keys to.

---

## Groups and layouts

A **group** bundles connections that should run together as panes within one
tmux session. Each group **owns its layout** — the screen-map geometry is a
property of the group, not a separate top-level concept.

```yaml
groups:
  - id: backend
    name: "Backend services"
    color: "#3FA9F5"               # rendered in sidebar + screen map
    members: [api-service, worker]
    launch_order: parallel         # sequential | parallel
    launch_delay_ms: 0
    isolation: shared              # shared | per-group
    layout_conflict: move          # move | keep | error
    auto_attach: false
```

- **`isolation: shared`** — all groups attach to one tmux session named
  `cpsm-shared`. Pane indices are global across the session.
- **`isolation: per-group`** — each group gets a session named after its id.

The pane geometry for a group is described by viewports placed at percentage
coordinates on each physical monitor:

```yaml
screen_layouts:
  - id: backend-layout
    name: "Backend on monitor 0"
    monitors:
      - identifier: "DP-1"          # OS-reported monitor name (optional)
        monitor_index_hint: 0       # fallback when identifier doesn't match
        viewports:
          - id: top-left
            geometry_pct: { x:  0, y:  0, w: 50, h: 50 }
            tmux_layout: tiled       # tiled | even-h | even-v | main-h | main-v | custom
            panes:
              - { connection_id: api-service }
              - { connection_id: worker }
```

Validation enforces:
- viewport ids unique within a monitor;
- viewports within one monitor cannot overlap by more than 1% area;
- a `connection_id` cannot appear twice in the same viewport;
- `inherits_from` must reference an existing layout (no cycles).

CPSM also supports nested **split trees** (mixed horizontal/vertical splits
with explicit ratios) — automatically derived from the flat `panes` list when
absent, edited live in the screen map widget when present.

---

## Folders

Folders let you organise a long sidebar into nested trees. They are purely
cosmetic: a folder never changes how a connection or group launches, and
nothing about tmux sessions, layouts or group membership depends on them.

- **Two separate trees.** The Connections tree and the Groups tree each have
  their own folders. A connection folder named `Prod` and a group folder
  named `Prod` are unrelated, and an item can never be moved from one tree to
  the other.
- **Paths.** A folder is a `/`-separated path such as `Prod/Web/Edge`. Each
  segment is trimmed of surrounding whitespace. Empty segments, a leading or
  trailing `/`, control characters, names longer than 64 characters and trees
  deeper than 8 levels are rejected.
- **Where they live in the file.** Each connection and group takes an
  optional `folder`. The document-level `connection_folders` and
  `group_folders` lists record folders that hold nothing yet, so an empty
  folder survives a restart. Any folder an item points at, and every ancestor
  of it, exists automatically and needs no list entry. When the last item
  leaves such a folder (deleted, moved, or given another folder in its
  editor), CPSM records the folder in the list, so it stays put rather than
  disappearing with the item.

```yaml
schema_version: 1
connections:
  - id: web-1
    name: "Web 1"
    launch_profile: claude-local
    project_folder: ~/code/web
    claude_options: "--resume"
    folder: Prod/Web               # shown under Prod > Web
  - id: db-1
    name: "DB 1"
    launch_profile: local-shell
    project_folder: ~/db
    folder: Prod
  - id: scratch
    name: "Scratch"
    launch_profile: local-shell
    project_folder: ~/scratch      # no folder: shown at the top level
groups:
  - id: prod-stack
    name: "Prod stack"
    members: [web-1, db-1]
    folder: Teams/Platform         # group folders are a separate tree
connection_folders: [Staging]      # an empty connection folder
group_folders: [Archive]           # an empty group folder
```

`folder`, `connection_folders` and `group_folders` are only written when
something uses them, so a config with no folders saves byte-for-byte as it
did before, and `schema_version` stays `1`. An older CPSM that predates
folders rejects a config that uses these fields (unknown keys are an error),
so remove them, or keep a copy, before downgrading.

### Working with folders

- **Create** — right-click the **Connections** or **Groups** heading, or an
  existing folder, and choose **New Folder…**. From a folder the new one is
  created inside it.
- **Rename** — right-click a folder, **Rename Folder…**. Everything inside
  follows the new name.
- **Delete** — right-click a folder, **Delete Folder**. Its contents move up
  one level (subfolders and items go to the parent, or to the top level);
  if the parent already has a folder of the same name the two are merged.
  Deleting a folder never deletes a connection or group.
- **Move** — right-click one or more selected connections (or groups) and
  choose **Move to Folder…**, then pick a destination in the picker (or the
  top level).
- **Drag and drop** — drag connections, groups or whole folders onto a
  folder to move them there, onto the **Connections** / **Groups** heading
  for the top level, or onto an item to join its folder. Drops across the two
  trees, into a folder's own subtree, or onto discovered sessions are
  refused. Dragging a connection out to the Screens canvas still works as
  before.
- **New items in a folder** — a folder's menu also has **New Connection…** /
  **New Group…**, with the Folder field pre-filled.
- **Editors** — the connection and group editors have a **Folder** field.
  Pick an existing folder or type a new path (`Prod/Web`); leave it empty for
  the top level. Invalid paths show an error and block saving.

Folders sort before items, and empty folders are shown. Inside each folder,
connections follow the sidebar's sort mode (by group, or A→Z), and groups are
always A→Z. Searching matches connection names; a group is shown when one of
its member connections matches (a group's own name is not searched). Only the
folders that contain a shown item (plus their ancestors) stay visible,
expanded so the matches can be seen; this does not overwrite which folders you
had open, and clearing the search restores them. Open/closed state is
remembered across refreshes of the sidebar.

---

## GUI tour

CPSM is GUI-only. Everything is reachable from menus, the sidebar, or the
screen map.

### Window layout

```
┌──────────────────────────────────────────────────────────────────┐
│ Menu bar:   File │ Edit │ View │ Sessions │ Tools │ Help         │
│ Toolbar                                                          │
├──────────────────┬───────────────────────────┬───────────────────┤
│ Sidebar          │ [Screens] Active Sessions │ Inspector         │
│ (dock left)      │ (visual screen map)       │ (dock right)      │
│                  │                           │                   │
│  ▼ Connections   │  ┌────────┬────────┐      │  Properties of    │
│    api-service   │  │  api…  │ worker │      │  the selected     │
│    worker        │  ├────────┴────────┤      │  sidebar item     │
│                  │  │   web-frontend  │      │                   │
│  ▼ Groups        │  └─────────────────┘      │                   │
│    backend       │                           │                   │
│                  │                           │                   │
│  ▼ Discovered    │                           │                   │
│    (auto-found)  │                           │                   │
├──────────────────┴───────────────────────────┴───────────────────┤
│ Status bar: config path · multiplexer health · validation status │
└──────────────────────────────────────────────────────────────────┘
```

- **Sidebar** (dock, left) — Connections, Groups, and Discovered. Each
  Connection nests under its Group, and matched discovered sessions nest
  under their owning Connection. Double-clicking a connection opens it (the
  same as Launch); right-click → **Edit…** edits it.
- **Screens tab** (centre, shown at startup) — live render of your physical
  monitors with the active group's layout overlaid. Drag/drop, splits, status
  colors, etc.
- **Active Sessions tab** (centre) — one row per running pane; see
  [Active Sessions](#active-sessions). Ctrl+1 and Ctrl+2 switch tabs.
- **Inspector** (dock, right) — properties of the currently-selected
  sidebar item. Toggle with **View → Toggle Inspector** (F4).
- **Status bar** (bottom) — current `.cpsm.yaml` path, multiplexer health,
  validation state.

### Menu bar

| Menu | Items |
|---|---|
| **File** | New Connection · New Group · Open Config · Import (legacy YAML) · Quit |
| **Edit** | Find |
| **View** | Toggle Inspector |
| **Sessions** | Launch (selected) · Stop · Reconnect |
| **Tools** | Launcher Templates · Manage SSH Keys · Settings |
| **Help** | About |

Saves and validation happen automatically — there is no explicit Save or
Validate command.

### Active Sessions

Lists every pane CPSM's status poll sees, including ones it did not start;
empty-slot placeholders are left out. The first column, **Actions**, holds the
row's buttons. The other columns: **Status** (coloured dot),
**Profile** (glyph), **Connection** (its name; the connection's id if it has since
been deleted; the tmux pane id for a pane CPSM did not start), **tmux Target** (`session:pane`) and **Started** (when
the tab first saw the pane). **Launched From** and **Latency** are present but
not filled in yet.

Each row shows the actions that apply to it:

| Button | Shown for | What it does |
|---|---|---|
| **Attach** | every pane | Opens a terminal on the pane's tmux session, unless one is already attached |
| **Reconnect** | panes of a known connection | Restarts that pane, as Reconnect does elsewhere |
| **Kill** | panes CPSM started, not on a legacy server | Asks first, then ends that pane only |

### When no terminal can be opened

A launch or Reconnect whose session is running but has no usable terminal
to show it still succeeds, with the warning `Session '…' is running, but no
terminal could be opened.` `cpsm launch`, `launch-group` and `launch-scene`
print it as `[WARN]` and exit 0. The GUI shows it in a dialog the first time
for each session, then in the status bar. **Attach** on the Active Sessions
tab reports it as a failure, since a terminal is all it is for.

### Connection editor

Profile-aware form: fields appear/disappear as you switch `launch_profile`.
Validates as you type; saves are gated on a clean validation pass.

To edit a connection, right-click it → **Edit…**. Double-clicking it does not
edit: it opens the connection, the same as Launch.

Covered:
- identity (id, name, profile)
- network (host, port, user, jump host, keepalive, connection timeout)
- auth (`identity_file_ref`, `auth_method`, `sudo_user`)
- environment (`env` key/value table, `pre_commands`, `post_commands`)
- launch behavior (`claude_options`, `project_folder`, `custom_template_id`)
- reconnect policy (auto-reconnect, backoff, max attempts)
- metadata (tags, notes)

Duplicating a connection auto-opens the editor on the new copy.

### Group editor

Drag connections into the members list, set color, isolation, launch order,
and the default layout.

### Layout editor

Add/remove monitors, rename viewports, edit geometry numerically, pick the
tmux layout per viewport.

### Screens canvas

A live render of your physical monitors with the active group's layout
overlaid.

- **Drag-drop** — drag a connection from the sidebar onto a viewport edge or
  center. Edge zones split, center zone replaces. Ambiguous center drops
  open a disambiguation popup.
- **Modifiers** — `Shift` forces horizontal split, `Ctrl` forces vertical,
  `Alt` swaps with the existing pane.
- **Multi-group overlay** — toggle multiple groups visible at once;
  conflicting panes are marked.
- **Status colors** (4-state model) — green (running + attached), amber
  (running, detached), red (failed/exited), gray (unknown / not yet polled).
- **Empty-pane preservation** — removing a pane leaves a `_placeholder.sh`
  process so neighbors never shift; close the placeholder explicitly to
  re-tile.

### SSH key manager

**Tools → Manage SSH Keys.** Generate keys with `ed25519`/`rsa`/`ecdsa`,
deploy via `ssh-copy-id`, and review which connections each key was deployed
to. Passphrases are stored in the OS keychain (libsecret on Linux,
Credential Manager on Windows, Keychain on macOS) — never in YAML.

### Launcher templates dialog

**Tools → Launcher Templates.** CRUD for the `launch_templates[]` array.
Live preview of the rendered bash against a sample connection.

### Settings dialog

**Tools → Settings.** All keys from the [`settings` block](#settings-block),
plus a multiplexer auto-detect + path probe button.

### Other dialogs

These are reached from context menus, the screen map, or the launch flow —
not the menu bar.

- **Welcome** — first-run dispatcher (Open / Import / Empty).
- **Config load error** — at startup, when the config cannot be loaded (Quit /
  Back up and start fresh).
- **Adopt session** — right-click a Discovered session to claim it as a CPSM
  connection (pre-fills from the discovery data).
- **Launch conflict** — when launching a connection that already has a live
  session: focus existing, kill+relaunch, or open in a new pane.
- **Generate / deploy SSH key** — wizards wrapping `ssh-keygen` and
  `ssh-copy-id`.
- **Drop disambiguation** — when a center-drop on the screen map is
  ambiguous (replace? split? swap?).
- **Screens save** — confirm overwrite when saving over an existing layout.
- **Validation errors** — modal popup if an auto-save would write an
  invalid document; lists every issue with click-to-jump.
- **About** — version, license, build info.

---

## SSH key management

```yaml
ssh_keys:
  - id: prod-key
    name: "Production deploy key"
    type: ed25519
    private_path: ~/.ssh/cpsm_prod_ed25519
    public_path:  ~/.ssh/cpsm_prod_ed25519.pub
    passphrase_ref: keyring://cpsm/prod-key       # OS keychain only
    created_at: 2026-04-01T12:00:00Z
    deployments:
      - connection_id: api-service
        deployed_at:   2026-04-01T12:05:00Z
        method:        ssh-copy-id
```

- **Keys never live in YAML.** Only paths and a keyring reference.
- **Auth method per connection:**
  - `ask` — prompt on first launch and remember the choice;
  - `key` — always use `identity_file_ref`, deploy if needed. The key is
    *pinned*: see [SSH identity pinning](#ssh-identity-pinning);
  - `password` — force password auth (never prompt for key).
- **Deployment tracking** — every successful `ssh-copy-id` writes an entry
  under the key's `deployments[]` list.

Edit the registry from **Tools → Manage SSH Keys**.


### SSH identity pinning

Whenever CPSM hands `ssh` an explicit key with `-i`, it also passes
`-o IdentitiesOnly=yes`:

```
ssh -o IdentitiesOnly=yes -i ~/.ssh/utility root@192.0.2.44
```

**Why.** `-i` alone does not restrict ssh to that key. OpenSSH treats it as an
*addition* to the identities it already intends to offer — every key held by
`ssh-agent`, plus the default `~/.ssh/id_*` files. `ssh -G host` reports the
default plainly:

```
$ ssh -G example.com | grep -i '^identitiesonly'
identitiesonly no
```

Two consequences. The key a connection is configured with need not be the key
that actually authenticates, so any server-side authorisation keyed to the
intended key is bypassed with no signal to the operator. And `sshd`'s default
`MaxAuthTries` is 6, so an agent holding more keys than that can have the
connection torn down with *"Too many authentication failures"* before the
right key is ever offered.

Pinning remains compatible with `ssh-agent`: the agent still performs the
signing, it simply may no longer volunteer keys nobody asked for.

> **Scope of these claims.** The four statements above are about *OpenSSH's*
> documented behaviour, not CPSM's: that `-i` is additive, that
> `IdentitiesOnly` defaults to `no`, that `sshd`'s `MaxAuthTries` defaults to
> 6, and that the pin restricts which identities are *offered* rather than
> whether the agent may sign. They were verified against **OpenSSH 9.7p1**
> (`ssh -G`, `man ssh_config`, `man sshd_config`) and are not pinned by any
> test in this repository — CPSM's own test suite asserts the argv CPSM
> *builds*, which is a different claim. If your OpenSSH differs, trust your
> `ssh -G` output over this paragraph.

**Where it applies.** Every path that passes an explicit key — the launcher
templates (`ssh-shell`, `claude-remote`, including their `scp` upload), the
status and correlation probes, the remote-control preflight, and the
connection-test worker.

**Where it deliberately does not.** Key *deployment* (`Tools → Manage SSH
Keys`, and the automatic deploy on first launch). Deployment is the bootstrap
case: the key being installed is by definition not yet in the target's
`authorized_keys`, so the connection has to authenticate by some other means —
an existing agent key, a password, or a pre-existing default key. Pinning would
narrow exactly that set and break deploying to any host reachable only via an
agent-held key. Where a stronger constraint is wanted, the password path
already forces `PubkeyAuthentication=no` and `IdentityAgent=none`.

**Overriding it.** Set `IdentitiesOnly` yourself in `default_ssh_options` and
CPSM will not add its own — your value wins, in any spelling `ssh` accepts
(`-o IdentitiesOnly=no`, `-oIdentitiesOnly=no`, any case). CPSM only fills the
gap when you have expressed no preference.

---

## Session discovery and adoption

CPSM walks `/proc` (Linux) on every poll cycle and classifies running
processes into:

- **`claude-local`** — a local `claude` process you started outside CPSM.
- **`claude-remote`** — an `ssh ... claude` invocation.
- **`ssh-shell`** — a plain interactive `ssh`.
- **`tmux-session`** — a `tmux` server you might want to attach.

Discovered sessions show up under the sidebar's **Discovered** node and are
**auto-correlated** to existing connections by:

1. **`claude-local` matcher** — exact `cwd` match against
   `connections[].project_folder`.
2. **Remote host+user matcher** — single match → assigned. Multiple matches
   sharing host+user (e.g. three `root@192.0.2.44` connections that differ
   only by `project_folder`) are deferred to step 3.
3. **Remote probe** — CPSM SSHes into the remote, reads `/proc` for the ssh
   peer's PID, extracts its `cwd`, and matches that against each candidate
   Connection's `project_folder`.

Right-click a discovered row → **Adopt** to convert it into a real
`connections[]` entry, pre-filled from the discovery data.

Set `CPSM_LOG_LEVEL=INFO` in the environment to trace probe activity:

```bash
CPSM_LOG_LEVEL=INFO ./CPSM-0.3.0-x86_64.AppImage 2>/tmp/cpsm.log
```

---

## Cross-platform notes

| Platform | Multiplexer | Terminal default | Notes |
|---|---|---|---|
| Linux | `tmux` | `gnome-terminal` / `konsole` / `xterm` (auto) | Primary target. `python-xlib` enables monitor-name fallback. |
| Windows | `itmux` (tmux-compatible) | Windows Terminal (`wt`) | Sockets via named pipes. PowerShell quoting handled internally. |
| Windows | `PSMUX` (PowerShell-native) | Windows Terminal | JSON cmdlet output; pixel vs cell geometry normalized in the backend. |
| macOS | `tmux` | iTerm2 / Terminal.app | Untested on every release; should work for `claude-remote` and `ssh-shell`. |

`settings.default_multiplexer: auto` probes for tmux first, then itmux, then
PSMUX. Override per environment by setting `CPSM_MULTIPLEXER`.

---

## Building from source

```bash
# Prerequisites: Python 3.11+, libsecret-1-0 + libssl3 on Linux
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Run tests
pytest -q

# Lint + type-check
ruff check .
mypy cpsm

# Build a one-folder PyInstaller bundle (dist/cpsm/)
pyinstaller --noconfirm packaging/cpsm.spec

# Build the Linux AppImage
# (NOT appimage-builder — its AppRun LD_PRELOADs libapprun_hooks.so and
#  leaks ~413 MB/day; see docs/MEMORY-LEAK-INVESTIGATION.md)
CPSM_VERSION=$(python -c 'import cpsm; print(cpsm.__version__)') scripts/build_appimage_plain.sh

# Build the .deb and .rpm from dist/cpsm/ into dist-packages/
# (needs dpkg-deb, plus rpmbuild or podman; see the script header)
CPSM_VERSION=$(python -c 'import cpsm; print(cpsm.__version__)') scripts/build_linux_packages.sh
```

### Releasing

Before tagging `v<version>`, add `docs/release-notes/v<version>.md` (the
version must equal `cpsm.__version__`). `release.yml` fails the release if that
file is missing or empty, and publishes it as the GitHub release body. A test
also scans the notes for private IPs, email addresses, home-directory paths and
internal hostnames, so keep them free of those.

The minimal buildable fileset (for distributing source):

```
cpsm/                                # entire package incl. resources/
pyproject.toml
README.md
LICENSE
packaging/cpsm.spec
scripts/build_appimage_plain.sh       # Linux AppImage build
scripts/build_linux_packages.sh       # Linux .deb and .rpm build
packaging/linux/                      # desktop entry used by the packages
install.sh                           # Linux installer
tests/                               # strongly recommended
docs/SPEC-v1.3.md                    # design spec
```

`build/`, `dist/`, `dist-packages/`, `AppDir/`, `appimage-build/`, `.venv/`, `__pycache__/`,
`.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, and the AppImage itself are
all regenerated on build.

---

## Configuration paths and env vars

Config path is resolved in this order (first hit wins):

1. `$CPSM_CONFIG` environment variable
2. `$XDG_CONFIG_HOME/cpsm/.cpsm.yaml` (Linux) /
   `%APPDATA%\cpsm\.cpsm.yaml` (Windows)
3. `~/.cpsm.yaml`

Env vars CPSM honors:

| Var | Effect |
|---|---|
| `CPSM_CONFIG` | Override the config-file path |
| `CPSM_LOG_LEVEL` | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL` — overrides `settings.log_level` |
| `CPSM_MULTIPLEXER` | Force `tmux`/`itmux`/`psmux` |
| `XDG_CONFIG_HOME` | Standard Linux config root |
| `APPDATA` | Standard Windows config root |

---

## Contributing

Issues and pull requests are welcome at
<https://github.com/ipswitch8/CPSM>.

Before opening a PR:

```bash
pip install -e ".[dev]"

# lint-and-type
ruff check cpsm tests
ruff format --check cpsm tests
mypy cpsm
pytest tests/lint/test_no_real_infrastructure.py -q --no-cov

# tests
QT_QPA_PLATFORM=offscreen pytest -q     # the full suite must pass
```

CI runs these jobs:

| Job | Runner | Python | Commands |
|---|---|---|---|
| `lint-and-type` | `ubuntu-latest` | 3.11, 3.12 | `ruff check cpsm tests`, `ruff format --check cpsm tests`, `mypy cpsm` |
| `disclosure-lint` | `ubuntu-latest` | 3.11 | `pytest tests/lint/test_no_real_infrastructure.py -q --no-cov` |
| `test-linux` | `ubuntu-latest` | 3.11, 3.12 | `python -m cpsm --version`, `pytest -q` |
| `test-windows` | `windows-latest` | 3.11, 3.12 | `python -m cpsm --version`, `pytest -q -m "not integration"` |
| `test-windows-tmux` | `windows-latest` | 3.12 | `pytest -v -rs --no-cov` on the files below |

`test-windows-tmux` installs MSYS2's tmux and runs:

- `tests/platform/test_windows_command_line.py`
- `tests/platform/test_tmux_backend_contract.py`
- `tests/platform/test_tmux_exact_session_integration.py`
- `tests/platform/test_pane_listing_integration.py`
- `tests/services/test_new_pane_removal.py`
- `tests/services/test_relaunch_keeps_panes.py`
- `tests/services/test_launcher_cleanup.py`
- `tests/services/test_launcher_replacement.py`

Two things worth knowing before you are surprised by a red build you cannot
reproduce:

- The `test-windows` job leaves out the integration tests. The files above run
  on Windows in `test-windows-tmux`; the other integration tests run in CI only
  in `test-linux`.
- The infrastructure-disclosure lint fails the build if a routable IP address,
  a vendor key name, or a developer's home directory reaches a tracked file.
  It is the check most likely to fail on an otherwise good change, because
  test fixtures are easy to seed by pasting from a real config. Use
  `192.0.2.x` / `198.51.100.x` / `203.0.113.x` (RFC 5737) and `example.com`
  (RFC 2606) instead.

The test suite is the specification for a lot of subtle behaviour — SSH
identity pinning, session discovery, layout reconciliation — so a change that
needs a test weakened is usually a change that needs rethinking.

---

## License

AGPLv3 — see [LICENSE](LICENSE).
