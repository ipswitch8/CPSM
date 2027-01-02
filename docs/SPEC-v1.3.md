# Design Specification: Cross-Platform Session Manager (CPSM) — v1.3

**Project Code Name:** CPSM (Claude Projects Session Manager)
**Target Users:** System administrators and engineers managing multiple SSH/tmux sessions
**Document Version:** 1.3
**Date:** 2026-04-26

## 1. Application Architecture

### 1.1 Framework: Python 3.11+ with PySide6 (Qt 6.6+)

PySide6 (LGPL Qt 6). Justified by native look on Linux/Windows, mature `QScreen` multi-monitor APIs, strong Qt threading, rich `QGraphicsScene` drag-drop, mature Python ecosystem (ruamel.yaml, cryptography, keyring, pydantic), Selenium-friendly via `objectName`/accessible names.

### 1.2 Layered Architecture

UI → Controllers → Services → Platform Abstraction → Data. Strict separation; UI does no I/O.

### 1.3 Module Layout

```
cpsm/
├── __main__.py
├── app.py
├── ui/
│   ├── main_window.py
│   ├── widgets/{screen_map,session_list,connection_form,group_panel,group_legend}.py
│   └── dialogs/{welcome,import_preview,reimport_merge,connection_editor,
│                group_editor,layout_editor,ssh_key_manager,settings,
│                launcher_templates,drop_disambiguation,validation_errors}.py
├── controllers/{session,config,layout,import,template}_controller.py
├── services/{config,session,key,monitor,import,layout,template}_service.py
├── platform/{base,tmux_backend,itmux_backend,psmux_backend,
│             terminal_launcher,ssh_binary,paths}.py
├── data/{schema,repository,importer,migrations}.py
├── workers/{ssh_worker,status_poller,reconnect_worker}.py
└── resources/
    ├── icons/
    ├── launcher_templates/{claude-remote,claude-local,ssh-shell,
    │                        local-shell,_placeholder}.sh
    └── translations/
```

### 1.5 Threading

UI thread: Qt event loop only. `QThreadPool` for short ops. `QThread` for status poller + reconnect workers. Cancellation via `QAtomicInt`. No asyncio.

## 2. Data Model

### 2.1 Filename

Canonical `.cpsm.yaml`. Resolution: `--config` → `$CPSM_CONFIG` → `$XDG_CONFIG_HOME/cpsm/.cpsm.yaml` (Linux) / `%APPDATA%\cpsm\.cpsm.yaml` (Windows) → `~/.cpsm.yaml`. Legacy `.claude-projects.yaml` is read-only input.

### 2.2 Schema (annotated)

```yaml
schema_version: 1

settings:
  default_multiplexer: tmux           # tmux|itmux|psmux|auto
  default_terminal: auto              # auto|wt|gnome-terminal|konsole|alacritty|kitty|xterm|wezterm
  ssh_binary: auto                    # auto|openssh|plink
  default_claude_options: "--resume"
  default_ssh_options: "-o ConnectTimeout=10 -o ServerAliveInterval=30"
  known_hosts_strict: true
  status_poll_interval_ms: 3000
  layout_conflict_default: move       # move|keep|error
  layout_preserve_on_remove: true     # empty-slot placeholder vs kill+redistribute
  log_level: INFO
  # session_memory_max_mb: 6144       # optional, >=256; unset = about 40% of RAM
  # session_swap_max_mb: 2048         # optional, >=0; unset = min(2048, memory/3)
  # The two session_* keys are written only when set: builds older than them
  # reject unknown settings (extra="forbid") and would not load the file.

ssh_keys:
  - id: key-prod-2026
    name: "Production ed25519"
    type: ed25519                     # ed25519|rsa|ecdsa
    private_path: ~/.ssh/id_ed25519_prod
    public_path: ~/.ssh/id_ed25519_prod.pub
    passphrase_ref: keyring://cpsm/key-prod-2026
    created_at: 2026-01-15T10:00:00Z
    deployments:
      - { connection_id: web01, deployed_at: 2026-01-15T10:05:00Z, method: ssh-copy-id }

connections:
  - id: web01
    name: "WebApp-Frontend (prod)"
    launch_profile: claude-remote     # claude-remote|claude-local|ssh-shell|local-shell|custom
    host: dev.example.com
    port: 22
    user: ubuntu
    sudo_user: claude-user
    identity_file_ref: key-prod-2026
    jump_host: bastion
    project_folder: /opt/webapp/frontend
    claude_options: "--resume"
    env: { TERM: xterm-256color, LANG: en_US.UTF-8 }
    pre_commands: []
    post_commands: []
    keepalive_interval_s: 60
    connection_timeout_s: 15
    auto_reconnect: false
    auto_reconnect_on_clean_exit: false
    reconnect_backoff_ms: [1000, 3000, 10000, 30000]
    reconnect_max_attempts: 0          # 0 = unlimited
    tags: [production, web]
    notes: "..."

  - id: dotfiles
    name: "Dotfiles (local)"
    launch_profile: claude-local
    project_folder: ~/projects/dotfiles
    claude_options: "--resume"

  - id: bastion-shell
    launch_profile: ssh-shell
    name: "Bastion shell"
    host: bastion.example.com
    user: admin
    identity_file_ref: key-prod-2026
    project_folder: /var/log

  - id: scratch
    launch_profile: local-shell
    name: "Scratch shell"
    project_folder: ~/scratch

  - id: nspawn-dev
    launch_profile: custom
    name: "Dev container"
    custom_template_id: tpl-nspawn-machinectl
    project_folder: /var/lib/machines/dev/srv/app
    env: { MACHINE: dev }

groups:
  - id: project-1
    name: "Project 1"
    color: "#3b82f6"
    members: [web01, dotfiles, bastion-shell]
    launch_order: sequential          # sequential|parallel
    launch_delay_ms: 250
    default_layout_id: layout-project-1
    isolation: shared                 # shared|per-group
    layout_conflict: move             # move|keep|error
    auto_attach: true

screen_layouts:
  - id: layout-project-1
    name: "Project 1 — dual screen"
    inherits_from: null
    monitors:
      - identifier: "DELL-U2723QE-Screen1"
        monitor_index_hint: 0
        viewports:
          - id: vp-p1-main
            geometry_pct: { x: 0, y: 0, w: 100, h: 100 }
            tmux_window_name: "p1-main"
            tmux_layout: custom        # tiled|even-h|even-v|main-h|main-v|custom
            custom_layout_string: "f8b6,238x60,..."
            panes:
              - { connection_id: web01 }
              - { connection_id: null }    # empty slot, intentionally preserved
              - { connection_id: dotfiles }
              - { connection_id: bastion-shell }

scenes:
  - id: workday
    groups: [project-1, project-2]
    on_conflict: error                 # error|first-wins|last-wins

launch_templates:
  - id: tpl-nspawn-machinectl
    description: "Enter a systemd-nspawn container."
    bash: |
      machinectl shell {{user|root}}@{{env.MACHINE}} /bin/bash -c \
        "cd {{project_folder}} && exec bash -il"
```

### 2.3 Launch-Profile Field Matrix

| Field | claude-remote | claude-local | ssh-shell | local-shell | custom |
|---|:-:|:-:|:-:|:-:|:-:|
| host | required | forbidden | required | forbidden | optional |
| port | required | forbidden | required | forbidden | optional |
| user | required | forbidden | required | forbidden | optional |
| sudo_user | optional¹ | optional² | optional¹ | optional² | optional |
| identity_file_ref | required | forbidden | required | forbidden | optional |
| jump_host | optional | forbidden | optional | forbidden | optional |
| project_folder | required (remote) | required (local) | optional (remote cwd) | required (local) | optional |
| claude_options | optional³ | optional³ | forbidden | forbidden | optional |
| custom_template_id | forbidden | forbidden | forbidden | forbidden | required |
| keepalive_interval_s, connection_timeout_s | optional | forbidden | optional | forbidden | optional |
| env, pre_commands, post_commands, auto_reconnect family | optional | optional | optional | optional | optional |

¹ Remote `su - <sudo_user>`. ² Local `sudo`, under the target user's own service manager when it lingers, else `sudo -u <sudo_user> -i` (§7.2). ³ Extra command-line arguments for the `claude` executable only. Omitted, `null` or empty all mean plain `claude` with no arguments. The connection's own minimum (`project_folder`, plus `host`/`user` for claude-remote) is still required.

### 2.5 Validation Rules

- ID slug regex: `^[a-z0-9][a-z0-9-]{1,62}$`.
- FK integrity on save (jump_host, identity_file_ref, custom_template_id, members, panes[].connection_id, default_layout_id, inherits_from, scenes.groups). `null` connection_id skips FK check.
- jump_host chains acyclic, max depth 4.
- Discriminated union enforced per launch_profile.
- connections[].host, user and sudo_user may not start with `-`. The legacy importer skips such an entry and reports it.
- viewports[].id unique within layout. panes[].connection_id unique within viewport (treating null as not-a-key).
- Same non-null connection_id may appear across viewports/layouts (multi-group).
- geometry_pct: 0 ≤ x,y ≤ 100; w,h > 0; x+w ≤ 100; y+h ≤ 100.
- Viewports within a single monitor in a single layout: no overlap > 1%. Cross-layout overlap allowed.
- Folders (tree organisation, cosmetic only): each connection and group takes an optional `folder` (slash-separated path, e.g. `Prod/Web`); the document takes optional `connection_folders` / `group_folders` lists for empty folders. Paths are whitespace-trimmed per segment; the empty string, empty segments, a leading/trailing `/` and depth > 8 (`MAX_FOLDER_DEPTH`) are rejected. Doc-level lists are de-duplicated (order kept); ancestors of any used folder are implied. Unused folder keys are omitted on save. `schema_version` stays 1.
- Connection deletion when in any group: confirm + convert pane refs to null.

### 2.5.1 Folders

Folders organise the sidebar Connections and Groups trees. They are cosmetic only and never affect launch, tmux naming, layouts or group membership.

**Fields**
- `folder: str | null` (default `null` = top level) on every connection type (`claude-remote`, `claude-local`, `ssh-shell`, `local-shell`, `custom`) and on Group.
- `connection_folders: list[str]` and `group_folders: list[str]` on the document (default `[]`). Purpose: persist folders that currently contain nothing. Entries are normalised with the same path rules and de-duplicated, order kept.
- Implied folders: every non-null item `folder` and every ancestor of any listed or used folder exists without being listed. `Prod/Web/Edge` implies `Prod` and `Prod/Web`.
- Folders outlive their last item: before an item is deleted, moved, or saved from its editor, every current folder of that tree (listed or implied) is written into its document list (`folders.pin_folders`). An implied folder therefore stays when its last item leaves.

**Path rules** (single normaliser, `normalize_folder_path`)
- Separator is `/`. Whitespace is stripped per segment.
- Rejected: empty string (omit the key for the root), empty segments (`a//b`), leading or trailing `/`, any control character, depth > 8 (`MAX_FOLDER_DEPTH`), any segment longer than 64 characters (`MAX_FOLDER_SEGMENT_LENGTH`).
- A single folder name typed into the UI additionally must not contain `/`.

**Separate trees**: connection folders and group folders are independent namespaces. Folder operations only touch the tree's own list and item kind; moving between trees is not possible.

**Rendering**
- Nested folder rows appear under the Connections / Groups category; folders sort before items. Inside each folder, connections follow the existing sort mode (group-then-name with the "Not in any group" separator, or A→Z); groups are always A→Z. Empty folders are shown.
- Search is a case-insensitive substring match on connection names (name, or id when unnamed). A group is shown when at least one of its member connections matches; a group's own name is not matched. With a query only folders containing a shown item (and their ancestors) are shown, force-expanded; this does not overwrite the saved expansion state, which applies again when the search is cleared. Without a search, expansion (default expanded) persists across tree rebuilds and follows rename, move and delete.

**Management UX** (every change persists immediately through the normal auto-save)
- Category and folder context menus: New Folder...; the folder menu also has Rename Folder..., Delete Folder, and New Connection... / New Group... with the Folder field pre-filled.
- Item context menus: Move to Folder... (multi-select supported) opens a picker that includes the top level.
- Editors: connection and group editors have a Folder field (editable combo of existing folders; empty = top level; an invalid path blocks save).
- Drag and drop within the sidebar moves items (the whole selection) and folders onto a folder, a leaf's folder, or the category heading (top level). Refused: cross-tree, a folder into itself or a descendant, discovered rows. Dragging a connection to the Screens canvas is unchanged.
- Create / rename / move reject duplicates, invalid names and depth overflow with a message and change nothing. Rename and move rewrite the folder, its descendants and all item folders beneath it.
- Delete Folder moves contents up one level: items go to the parent (or the top level) and subfolders are re-parented (`A/B/C` becomes `A/C` when `A/B` is deleted); a same-named folder at the destination is merged. Connections and groups are never deleted.

**Save behaviour**: `folder` is omitted when null; `connection_folders` / `group_folders` are omitted when empty. A document with no folders therefore saves identically to one written before this feature. `schema_version` stays 1 (additive, optional fields).

**Compatibility**: models use `extra="forbid"`, so an older CPSM build rejects a config containing `folder`, `connection_folders` or `group_folders`. Remove them before opening the file with an older version.

Example (validated by the test suite against the real schema):

```yaml
schema_version: 1
connections:
  - id: web-1
    name: "Web 1"
    launch_profile: claude-remote
    host: web1.example.com
    user: deploy
    project_folder: /opt/webapp
    claude_options: "--resume"
    folder: Prod/Web
  - id: shell-1
    name: "Shell 1"
    launch_profile: ssh-shell
    host: ops.example.com
    user: ops
    folder: Prod
  - id: loose
    name: "Loose"
    launch_profile: local-shell
    project_folder: ~/scratch
groups:
  - id: prod-stack
    name: "Prod stack"
    members: [web-1, shell-1]
    folder: Teams/Platform
connection_folders: [Staging, Prod/Web/Edge]
group_folders: [Archive]
```

## 3. GUI

Main window: menu bar / toolbar / sidebar tree (with profile icons 🔗💻⌨$⚙) / tabbed main content (Screens, selected at startup, and Active Sessions; Connections and Groups are reached from the sidebar, not from tabs) / inspector dock / status bar.

Dialogs: dlg_welcome, dlg_import_preview, dlg_reimport_merge, dlg_connection_editor, dlg_group_editor, dlg_layout_editor, dlg_ssh_key_manager, dlg_generate_key, dlg_deploy_key, dlg_settings, dlg_launcher_templates, dlg_drop_disambiguation, dlg_validation_errors, dlg_about, dlg_confirm_destroy, dlg_launch_progress, dlg_config_load_error.

Selenium: every interactive widget gets stable `setObjectName()` from domain id (never positional indexes); `setAccessibleName()`, `setAccessibleDescription()`. CI lint enforces.

Shortcuts: Ctrl+N new conn, Ctrl+Shift+N new group, Ctrl+S save, Ctrl+O open, Ctrl+I import, Ctrl+L validate, F5 launch, Ctrl+Shift+L scene, Shift+F5 stop, Ctrl+R reconnect, F4 inspector, Ctrl+F find, Ctrl+1 Screens tab, Ctrl+2 Active Sessions tab, Ctrl+M Live↔Preview, Ctrl+T templates. Drag modifiers: Shift forces horizontal split, Ctrl forces vertical, Alt disables snap, Shift+drag-out forces Kill Pane.

## 4. YAML Editor

ruamel.yaml round-trip (typ='rt'). Pydantic v2 discriminated union on launch_profile. Atomic writes. Comments preserved. First-run welcome offers Import / Empty / Open. Import never modifies source `.claude-projects.yaml`. Re-import shows three-way merge: File → Import into an existing config opens `dlg_reimport_merge` and applies the per-connection decisions via `cpsm.data.reimport.apply_reimport` (Update takes only legacy-owned fields and keeps `folder` and other CPSM-only data; groups, layouts, keys, settings and folders are never overwritten); the live config is never replaced wholesale. Entries the importer skips are listed with their reasons after a first-run import and File → Import.

Only a missing config file is a first run. One that exists but cannot be loaded opens `dlg_config_load_error`, which lists the problems and offers Quit (default) or Back up and start fresh; the latter writes and verifies `<name>.<timestamp>.bak` beside the file before the Welcome dialog. `cpsm import --force` over such a file makes the same backup first and prints its path; if the backup fails, nothing is overwritten.

Connection Editor field set adapts to selected `launch_profile` (per §2.3). Switching profile clears now-forbidden fields with confirm. "Test Connection" runs `ssh -o BatchMode=yes -o ConnectTimeout=5 user@host true` for remote profiles, `Path.is_dir()` for local, renders preview for custom.

Group Editor: two-list drag-drop with profile icons; multi-group cue (info icon, tooltip). Color picker. launch_order, launch_delay_ms, default_layout_id, isolation, layout_conflict.

## 5. Sessions

### 5.1 Identity

One tmux session per connection: `cpsm-<connection_id>`. Multi-group launches reuse. `groups[].isolation: per-group` opts out → `cpsm-<group_id>-<connection_id>`.

### 5.2 Launch Profiles

| Profile | Behavior |
|---|---|
| claude-remote | SCP launcher → `ssh -tt … "su - <sudo_user> -c 'bash <script>'"` → cd → claude $opts → `[r/s/q]` loop |
| claude-local | cd → `claude $opts`, as `sudo_user` if set (§7.2) → `[r/s/q]` loop |
| ssh-shell | `ssh -tt user@host -- "[cd <folder>;] exec bash -il"` (no `[r/s/q]` loop) |
| local-shell | `cd <folder>; exec $SHELL -il` |
| custom | Renders launch_templates[<id>].bash via `{{...}}` mustache |

Built-in templates in `cpsm/resources/launcher_templates/`. User-editable via dlg_launcher_templates with "Restore Default".

### 5.3 Pane Lifecycle: Empty Pane vs Kill Pane

| Op | tmux command | Layout effect | Default trigger |
|---|---|---|---|
| Empty Pane | `respawn-pane -k -t <target> "bash <quoted tmpfile>"` (tmpfile holds `_placeholder.sh`) | None — geometry preserved | "Remove from Layout"; drag-out; connection deleted |
| Kill Pane | `kill-pane -t <target>` | tmux redistributes per current layout | Right-click → Kill Pane; Shift+drag-out |

`_placeholder.sh`:
```bash
#!/bin/bash
clear
printf '\033[2;37m[ empty slot — drop a connection here ]\033[0m\n'
exec sleep infinity
```

`settings.layout_preserve_on_remove: false` flips defaults to kill+redistribute.

### 5.4–5.6 Launch Flows

Single: `SessionService.launch(id)` → resolve session name → if the connection is already running, attach to it and stop (below) → render launcher to a tmpfile → ensure session exists with `remain-on-exit on` → `respawn-pane -k` with `bash <quoted tmpfile>` on the target pane → open a terminal attached to the session (no geometry is passed, so the terminal chooses its placement) → status poller picks up.

Already running: a live pane whose launcher is this connection's, in any window of any `cpsm-*` session on either server, means nothing is created or respawned. For a per-group launch, another per-group group's own sessions (`cpsm-<group_id>-<connection_id>`, `cpsm-group-<group_id>[-mon-<n>]`) do not count. A shared launch counts every live copy, a per-group group's included, so it creates nothing beside one. A dead pane does not count. While CPSM's own server answers with an error, every launch is refused (7.2). If it cannot list its sessions or their panes (no answer in time, or a failure), nothing is started on a guess (7.2, "CPSM's own server that does not list its panes"). A legacy server that cannot be asked does not stop the launch: see "A launch and a legacy server that fails" in 7.2.

Target pane (always a `%N` id): in a session this launch created, its only pane. In a session that already existed, the connection's own dead pane, else another dead pane, else a new split; a live pane is never respawned.

Group: resolve `default_layout_id` → one `cpsm-group-<group_id>-mon-<n>` session per monitor with a window per viewport → null-id panes spawn as `_placeholder.sh` → apply layout (split tree, custom_layout_string or preset) → one terminal per session (none for an existing session that already has a client). The terminal is given the matching live monitor's geometry only when the caller supplies the monitors, which the GUI does and `cpsm launch-group` and scene launches do not; launchers without placement support ignore it. Without a layout each member is launched as above; sequential honors launch_delay_ms, parallel via worker pool.

A layout launch reconciles sessions that already exist; on tmux and itmux, window *n* of a monitor's session holds its viewport *n*, counting from 0 (the PSMUX backend does not place a new window by index: it gets the next free one). A layout may list a connection on several viewports or monitors (once in any one viewport), and each such slot holds its own running copy. Live copies are kept, process and all: one already in its slot's window stays there, else one already in the slot's monitor session stays in that session. Only surplus copies are taken for a slot that has none, moved with `join-pane`: from another window, from another monitor's session (this group's sessions first), or from another `cpsm-*` session. A slot left without a copy gets a new one, so a connection listed twice runs twice. Nothing is copied from a legacy server, or across servers: a monitor that has no copy of a connection running on a legacy server, or on another server than its session, and can take none, does not start it and reports it already running. A legacy pane whose connection is listed on several viewports of its session goes to the last of them, and no copy is started for the others. CPSM's own panes are those running a CPSM launcher (a connection's or the placeholder), live or dead, and the shells the launch itself creates. It kills no other pane. In the group's sessions it kills those of its own that the layout no longer holds, including copies beyond the number of slots and the panes of viewports that were removed or emptied; of these, on a legacy server, it kills only the unused first shell of a window it has just added there (a connection left there is reported; 7.2 lists every kill CPSM makes there). An empty slot respawns the placeholder or dead pane in its window, else splits a new one; a live pane that is not CPSM's is never respawned, so a session can hold more panes than the layout. A monitor the layout emptied or no longer has loses its session (never one still holding a pane that could not be moved out), or only CPSM's panes if anything else is there; a session on a legacy server is left running, and reported. A layout that holds no pane at all is launched like a group without a layout, and the existing sessions are left as they are. Another per-group group's copy is never moved: a per-group launch starts its own beside it, and a shared launch reports it already running (5.4 above).

Scene: launches groups in order applying `on_conflict` (error/first-wins/last-wins).

No terminal: on every launch path (single, already running, group, scene, Reconnect) a session that is running but that no terminal could be opened for is a warning, not a failure. The result succeeds and carries `Session '<name>' is running, but no terminal could be opened.`; `cpsm launch`, `launch-group` and `launch-scene` print it as `[WARN]` (and include it in `--json`) and exit 0. The GUI shows it in a dialog once per session name per app run, and in the status bar after that. Attach from Active Sessions (5.8), which only opens a terminal, reports it as a failure.

### 5.7 Disconnect / Reconnect

Detection: status poller watches `#{pane_dead}`. `remain-on-exit on` keeps dead panes visible. `capture-pane -p -S -200` for last 2KB.

State: Connected (green) / Connecting (yellow) / Stale (orange) / Error (red) / Disconnected clean (gray) / Empty slot (dashed) / Host unreachable.

Profile semantics: claude-* have in-pane `[r/s/q]` loop, ssh-shell/local-shell don't. Reconnect of a pane: `respawn-pane -k -t <target> "bash <quoted tmpfile>"`.

GUI Reconnect of a connection: its pane is respawned in place, in whichever `cpsm-*` session and on whichever server it is, and other panes are left alone; a second live copy of the same instance is removed (reported instead on a legacy server). The instances are the shared one and each per-group group's own copy: the shared one is reconnected if there is one, and per-group copies are then left running; otherwise each per-group copy is reconnected. Reconnect from an Active Sessions row restarts that row's pane, and only the instance it belongs to (the shared one, or that per-group copy); if a copy of that instance is on a legacy server it is the one reconnected, since it cannot be removed. Reconnect leaves one running copy of an instance even when a layout lists the connection more than once: the others are stopped, the user is told which, and the next group launch starts them again. Adopt does the same to the other copies in its scope. If the connection has no pane left but something else runs in `cpsm-<connection_id>`, it is launched beside that (5.4). `cpsm-<connection_id>` is stopped and launched again only when nothing runs in it and the connection has no pane elsewhere. Nothing is stopped while a server cannot be asked: CPSM's own server fails in any way, or a legacy server does not answer in time. A legacy server that answers with an error is left out instead, so the reconnect goes ahead and the result warns (7.2).

What Reconnect does is decided again once its dialogs have closed, so a pane added meanwhile is spared. Before anything is stopped or replaced, Reconnect asks what a launch asks: authentication, then, when a session for the connection runs outside CPSM, adopt / launch anyway / skip. Cancel and skip change nothing, except that a Cancel after "SIGTERM for me" or "Force kill" cannot take the signal back: the outside process may still exit, and CPSM then does not resume it. Adopt closes the outside process first, then reconnects with `--continue` for Claude profiles. The sidebar, the Sessions menu and the Active Sessions rows all use this path. The screen map widget's pane menu has a Reconnect signal wired to it too, but no menu reachable in the app offers that item today.

Adopt, from a launch, a group launch, a Reconnect or a discovered row, ends with one instance resumed with `--continue`; where the group's layout lists the connection more than once, its other copies are started without `--continue`, so no two share the conversation. Two failures are exceptions: when such a connection's first start fails, its next copy is started without `--continue`, so the conversation is not resumed; and when the reply to an in-place restart is lost, the next copy started also gets `--continue`, so two can share it. If a CPSM pane already runs the connection (by the 5.4 rule for that launch), that pane is restarted with `--continue` in place, ending the conversation it held; a second live copy in the same scope is removed (reported on a legacy server) and other per-group copies are left alone. The adopt dialog says so when there is such a pane. Otherwise the connection is launched, including a group member that the group's layout has no pane for. If a server cannot be asked (in the sense above), the outside process is not closed. Once it is closed, a group launch resumes every adopted connection that is not running, whatever else happened: a member that failed, a group launch that raised, or a later adoption that was cancelled. One that cannot then be checked is not started; it, and one whose resume fails, is named in a dialog, and the others are still resumed. Where the failed resume was an in-place restart, that pane may still be running what it ran before, and it is not tried again.

Auto-reconnect: walks `reconnect_backoff_ms`; gates on non-zero exit by default; `auto_reconnect_on_clean_exit: true` overrides.

### 5.8 Active Sessions Panel

The Active Sessions tab, beside the Screens tab. It is a QTableView with one row per pane the status poller reports, including panes CPSM did not start. Empty-slot placeholder panes are excluded. A pane that disappears stays for one more poll.

| Column | Content |
|---|---|
| Status | Dot coloured by pane state |
| Profile | The connection's profile glyph; `?` when the pane belongs to no known connection |
| Connection | The connection's name. For a CPSM pane whose connection has been deleted, its id; for any other pane, the tmux pane id |
| Launched From | Empty (not populated) |
| tmux Target | `session:pane_id` |
| Started | Time the panel first saw the pane, not the time the pane was started |
| Latency | Empty (not populated) |
| Actions | Buttons below; one is shown only when it applies. On screen it is the first column, and is as wide as its buttons |

- **Attach** (every row) opens a terminal on the pane's tmux session, which shows that session's active window. A session that already has a client attached gets no second terminal, and the status bar says so.
- **Reconnect** (panes of a known connection) is the GUI Reconnect of 5.7 for that row's pane.
- **Kill** (panes CPSM started, except those on a legacy server) asks for confirmation, then runs `kill-pane` on that pane alone and deletes its launcher file if no other pane uses it. The connection's other panes and the session's other panes are left running.

Attach and Kill do nothing but report it if the pane is gone, or now runs something else.

## 6. Visual Screen Mapping

### 6.1 OS-Driven Detection

`QGuiApplication.screens()` → one `QScreen` per monitor. Used: geometry, availableGeometry, physicalSize, devicePixelRatio, orientation, manufacturer, model, serialNumber, name. Persistent identifier from manufacturer-model-serial (or index when EDID serial unavailable). Hot-plug via screenAdded/screenRemoved signals.

### 6.2 Widget

QGraphicsScene + QGraphicsView. Monitors as QGraphicsRectItem scaled to canvas (max 800px). Viewports as child rects at geometry_pct. Panes as children of viewports per tmux_layout. Profile glyph in pane corner. Empty-slot panes: dashed border, dim "▭ empty slot" label.

### 6.3 Mode Toggle: Live ↔ Preview (Ctrl+M)

### 6.4 Multi-Group Overlay

Group selector chips, edit-target dropdown, legend dock with eye/lock toggles, per-group save/revert. Auto-assigned colors, override via `groups[].color`. Other groups render at 50% opacity, locked.

### 6.5 Conflict Detection

Pairwise viewport intersection per monitor across visible groups. Red diagonal hatch on overlap regions.

### 6.6 Drop Targeting Zones

```
┌─────┬──────────────┬─────┐
│ TL  │     top      │ TR  │ ← top edge: split-window -v -b
├─────┼──────────────┼─────┤
│left │   center     │right│ ← left/right edges: split-window -h [-b]
│     │              │     │
├─────┼──────────────┼─────┤
│ BL  │   bottom     │ BR  │ ← bottom edge: split-window -v
└─────┴──────────────┴─────┘
```

Center on occupied: dlg_drop_disambiguation (Replace / Split right / Split below / Cancel). Center on empty-slot: silent respawn-pane.

Modifiers: Shift = force horizontal, Ctrl = force vertical, Alt = disable snap. Live hover preview of resulting geometry.

**What a layout launch did not do is said.** A session, window or pane that cannot be created (`new-session`, `new-window` or `split-window` fails, or tmux lists no pane in a window to fill) fails the connections that still had to be started there. If there are none, such as for empty slots or for panes due to move there, the error is on the group result instead. The same holds for a monitor's session that is left alone because its panes cannot be listed (a legacy server's, or one that failed to answer only after panes had been moved; see 7.2 for CPSM's own server before that), or because it turned out to exist while being created. A failed split does not stop a relaunch from moving or restarting the other panes of that viewport. Either kind of error makes the launch unsuccessful: the GUI shows it in a dialog and `cpsm` prints it as `ERROR:`. `launch-group` then exits non-zero only when no connection has a result, and `launch-scene` whenever a group failed.

Two things leave the launch successful and are warnings, printed by `cpsm` as `[WARN]` and shown by the GUI in a dialog once per message per app run, then in the status bar: a pane or session that should have gone is still there (a legacy server's, or one tmux would not kill), and the panes that are there are not as the layout draws them (tmux refused the arrangement, the reorder, a move between windows or an empty slot's placeholder). A session kept because it holds a pane the layout wants is not reported a second time, only any connection in it that the layout no longer has; no message asks for such a session to be stopped.

### 6.7 Gesture → tmux Map

| Gesture | Operation |
|---|---|
| Drag viewport (move/resize) | Update geometry_pct; in Live, TerminalLauncher.move(handle, x, y, w, h) if supported |
| Drop connection on empty-slot | `respawn-pane -k -t <target> "bash <quoted tmpfile>"` (geometry exact) |
| Drop connection on occupied edge | `split-window -h\|-v [-b] -t <target> -P -F <row starting #{pane_id}>` + `respawn-pane -k -t <new pane> "bash <quoted tmpfile>"` + capture/lock layout |
| Drop connection on occupied center | dlg_drop_disambiguation; on split, capture/lock layout |
| Drag pane to pane (same window, center) | `swap-pane -s <src> -t <dst>` |
| Drag pane to pane (same window, edge) | swap-pane then respawn source as placeholder (per layout_preserve_on_remove) |
| Drag pane across viewports/monitors | break-pane source (→ placeholder), move-pane to dst, split per drop zone |
| Drag pane out to empty space | `break-pane -s <src> -d` (new window, same session); source → placeholder |
| Right-click → Remove from Layout | `respawn-pane -k -t <target> "bash <quoted tmpfile>"` (tmpfile holds `_placeholder.sh`) |
| Right-click → Kill Pane | `kill-pane -t <target>` (warn) |
| Shift+drag-out | Force Kill Pane on source |
| Pane resize handle | `resize-pane -t <target> -x <w> -y <h>`; capture/lock layout |
| Apply preset (right-click) | `select-layout -t <window> tiled\|...`; warn about redistribution |
| Save Layout | `display-message -p "#{window_layout}"` → custom_layout_string; lock tmux_layout: custom |

### 6.8 Split-and-Lock Pattern

Every add/resize: issue tmux op → capture `#{window_layout}` → write to custom_layout_string → set tmux_layout: custom. Prevents silent redistribution.

## 7. Multiplexer Integration

### 7.1 Backend ABC

```python
class MultiplexerBackend(ABC):
    list_sessions, list_windows, list_panes
    new_session, attach_session, kill_session
    new_window, kill_window
    split_pane(target, direction, before=False), select_pane, swap_panes
    break_pane, move_pane, resize_pane
    send_keys, select_layout, capture_layout
    kill_pane, respawn_pane
    set_window_option, capture_pane
```

### 7.2 tmux Commands

All queries use `-F` pipe-delimited format strings; fields holding text a user or a pane can choose (session, window, title, commands, `@cpsm_run_as`) have `%`, `|`, line feed and carriage return escaped by tmux format substitution and restored after parsing, rows are split only on line feed, window rows without an `@N` id and pane rows without a `%N` id are dropped, and the reaper kills only an exact `%N`. ProcessRunner.run([...], timeout=5). `set-window-option remain-on-exit on` per CPSM-managed window. `capture-pane -p -S -200` for stderr. `split-window -b` for before-target splits.

**Rows cut short.** tmux 3.7+ stops printing a format after 100 ms (read from its source and modelled in the tests; not run against 3.7, on Windows or elsewhere), so a per-process marker ends each row of a session, window or pane listing, the rows `split-window`, `join-pane`, `new-window` and `break-pane` are read from, and the answer to whether a new pane is still bare. Other replies (the pane id from `new-session`, a pane's state, the layout string of a window) carry none. A cut listing is asked for again, then fails. A cut `split-window`, `join-pane`, `new-window` or `break-pane` reply is asked for again with `display-message`, by the pane id (the first field of the reply, or the caller's own), at most three times; the command is not repeated, and an answer about another pane is rejected. A drag between viewports goes on past an unusable `break-pane` reply; if the move then fails, the user is told the pane is running in a window of its own. Those errors say where a row was cut, or how long it was, and quote nothing tmux printed.

**No empty panes left by a failure.** This is the tmux backend's; the itmux and PSMUX backends, which CPSM does not construct, remove none. The pane made by `split-window`, `new-window` or `new-session` is the one named by the first field of the command's own `-P` reply, and for the first two only if that id was not listed just before. If the operation then fails before the pane is given its command, CPSM kills it, but only while it is alive, its start command is the one it was made with (none, or `default-command`) and it is running its shell. Otherwise, or if tmux cannot be asked, it is left, and a warning names it and says why. A pane left keeps its place in the layout. When `split-window`, `new-window` or `new-session` itself times out or fails, tmux may have made the pane but has named none, so nothing is killed and a warning is logged. A command addressed by position marks no pane as used unless `show-options` finds the target, as `display-message` answers about the active pane for a missing one.

**A failure never costs a running pane.** No tmux command that is refused, loses its reply or times out during a launch, reconcile or move kills or restarts a pane that was already running. A session made to move a pane into is kept even if `remain-on-exit` cannot be set on it. Every layout launch sets it again on window 0, where there is one, of each existing session it fills or reconciles (except on a legacy server), the ones just made for a move included, and the result carries a warning if it still cannot be set (`cpsm` prints it; the GUI does not show it). A pane whose `join-pane` to another session failed (and is not found there afterwards) stays where it is, is not killed by that launch, no copy is started for it at the destination, and the group result is a failure that names it. A move between windows of one session that fails is reported as a warning, which the GUI shows (below). A session is killed as empty only when a listing of every server shows it has no pane, and a session that turns out to exist while being created is left as it is.

#### tmux server and sockets (Linux/macOS)

- New sessions go to CPSM's own server, `tmux -L cpsm`.
- With scope isolation available, that server is the user service `cpsm-tmux-cpsm` in `cpsm.slice` (`Type=forking`, `KillMode=process`, `OOMPolicy=continue`, `MemoryMax=512M`, `MemorySwapMax=0`, `--collect`), started on demand with `start-server ; set-option -s exit-empty off`; the first `new-session` sets `exit-empty on`. No bootstrap session exists, and the server ends with its last session. Clients pass `-N`, so CPSM never starts the server as its own child. When the isolation probe fails, the server starts the ordinary way and the warning banner stays.
- Before every new pane, CPSM's whole environment is copied to the server, and the session's own entries for those names are dropped. A variable copied earlier that CPSM no longer has is unset. Any of these that CPSM does not have is unset too, even if it was never copied: `DISPLAY`, `WAYLAND_DISPLAY`, `XAUTHORITY`, `SSH_AUTH_SOCK`, `LANG`, `LANGUAGE`, `LC_ALL`, `LC_ADDRESS`, `LC_COLLATE`, `LC_CTYPE`, `LC_IDENTIFICATION`, `LC_MEASUREMENT`, `LC_MESSAGES`, `LC_MONETARY`, `LC_NAME`, `LC_NUMERIC`, `LC_PAPER`, `LC_TELEPHONE`, `LC_TIME`. `PATH` is never unset. Values go to `tmux source-file -` on stdin, never on a command line or into the log. Not copied, and unset on the server, because they describe whatever started CPSM: `ALACRITTY_SOCKET`, `ALACRITTY_WINDOW_ID`, `APPDIR`, `APPIMAGE`, `ARGV0`, `CLAUDECODE`, `COLUMNS`, `DESKTOP_STARTUP_ID`, `GIO_LAUNCHED_DESKTOP_FILE`, `GIO_LAUNCHED_DESKTOP_FILE_PID`, `GNOME_TERMINAL_SCREEN`, `GNOME_TERMINAL_SERVICE`, `INVOCATION_ID`, `JOURNAL_STREAM`, `KITTY_LISTEN_ON`, `KITTY_PID`, `KITTY_WINDOW_ID`, `KONSOLE_DBUS_SERVICE`, `KONSOLE_DBUS_SESSION`, `KONSOLE_DBUS_WINDOW`, `LINES`, `LISTEN_FDNAMES`, `LISTEN_FDS`, `LISTEN_PID`, `MANAGERPID`, `MEMORY_PRESSURE_WATCH`, `MEMORY_PRESSURE_WRITE`, `NOTIFY_SOCKET`, `OLDPWD`, `OWD`, `PWD`, `SHLVL`, `STY`, `SYSTEMD_EXEC_PID`, `TERM`, `TERMCAP`, `TERM_PROGRAM`, `TERM_PROGRAM_VERSION`, `TMUX`, `TMUX_PANE`, `WATCHDOG_PID`, `WATCHDOG_USEC`, `WEZTERM_PANE`, `WEZTERM_UNIX_SOCKET`, `WINDOW`, `WINDOWID`, `XDG_ACTIVATION_TOKEN`, `_`, `_MEIPASS2` and `_PYI_*`.
- Sessions already on the previously used server (the default socket, and `$TMUX`'s socket if CPSM runs inside another tmux) are listed, attached, polled, reconnected and stopped on that socket until they end. CPSM never starts, kills or restarts that server, and stops querying it once it is gone. Panes cannot move between servers: a connection running on the other server is left there and not started a second time. Pane ids from that server carry a `~<n>` suffix.
- At GUI startup, with scope isolation available, a legacy server in a CPSM GUI cgroup (the systemd XDG application unit of the desktop id `cpsm` or `net.itwerx.cpsm`, of any instance) is moved without a restart: the server into `cpsm-tmux-legacy-*.scope`, and each pane of a `cpsm-*` session with its processes into `cpsm-session-legacy-*.scope`, both in `cpsm.slice`, `OOMPolicy=continue`, no memory limits. A server elsewhere (for example one started from a terminal, even the one CPSM was started from) is left alone, as are panes of other sessions on a moved server and anything that fails to move.
- A legacy server that answers with an error (for example `protocol version mismatch` after a tmux upgrade) is not treated as empty. Its sessions are hidden and nothing but read queries is sent to it. Launches go ahead on the dedicated server as the table below sets out. The condition is logged once and shown once in a GUI notice.
- **A launch and a legacy server that fails.** A launch (single, group or scene; a relaunch is one) asks each legacy server to list its sessions and then its panes. A failed listing means "unknown", not "nothing there", and it does not stop the launch. A timeout, a refusal, a lost reply and an error with no message are treated alike:

  | What the server does in this launch | Connections it is known to hold | Other connections |
  |---|---|---|
  | Answers both listings | routed to it as above | launched as usual |
  | Listed its panes earlier, now fails in any way | not launched; the result names the session they were last seen in | launched as usual |
  | Lists its sessions but never its panes | not launched if a session name shows it (`cpsm-<connection_id>` or `cpsm-<group_id>-<connection_id>`); the result names that session. A group's monitor session on that server is left alone, and its monitor's connections are reported as not launched | launched, with the warning below |
  | Never answers, refused or timed out | none are known | launched, with the warning below |
  | Is gone (no server on the socket) | none | launched as usual, no warning |

  The warning names the socket, the error and each connection this launch started: it "may now be running twice". A connection that was not started, or was already running, is not named, and with none started there is no warning. It stays even if the server answers later in the launch.

  A failure that comes back quickly is asked again (up to three times the first time, once after that). A listing that timed out is not asked for again in that launch, and a server that did not list its sessions is not asked for its panes, so a server that never answers costs a launch one timeout (two if at first only its panes listing is silent). One that stops answering after it has listed its panes can cost several, since other commands sent to it time out too. Parallel launches and the groups of a scene share this. Once a server has not answered in time, a check of its panes that must pass before anything is killed fails without asking it, so nothing is killed on a guess. A server found to be gone is not asked again, and the last error a server answered with is kept until it answers; nothing else learnt carries over to a later launch. Reconnect and resume of a running connection are not launches: they stop panes, never go by an earlier listing, and do nothing while a server cannot be asked (as defined in 5.7). If a launch did start a second copy, Stop ends only a session named `cpsm-<connection_id>`, CPSM's own before one on a legacy server; a copy in a group or per-group session is not ended by it. What Reconnect does with the two copies is set out in 5.7. A later launch does not warn again about a copy that already exists.
- CPSM's own server can answer with an error too (it outlives CPSM, so a tmux upgrade leaves it speaking another protocol). Every listing of it then fails instead of reading as empty, and every launch is refused with "CPSM's tmux server is not responding (<tmux's error>)", which says to attach manually with `tmux -L cpsm` or end it. Reconnect is refused before anything is killed, nothing is written to that server, no other server is started on its socket and it is never killed. Polling goes on, sessions on legacy servers stay usable, and the GUI says so once.
- **CPSM's own server that does not list its panes.** For a listing of panes, no answer in time, an error and a reply without a word are treated alike, and unlike a legacy server's silence this is never only a warning (a listing of sessions that ends without a word is taken as no server):
  - A single launch, and each member of a group without a layout, is refused ("Could not tell whether '<connection_id>' is running") unless the connection is found running, on another server or by asking again; it is then reported as already running. While no `cpsm-*` session exists on any server there is no pane to ask about and this check does not refuse, though the launch still fails if tmux cannot list the panes of the session it then makes. A member checked once a session exists is refused like any other.
  - A group launch with a layout asks each session in turn when the one listing of all panes fails. It goes on only if every `cpsm-*` session on CPSM's own server answers. The whole group is refused, naming the sessions, if one does not. It is refused too, naming none, if the listing of all panes fails while that server has named no session and another server lists some, as CPSM cannot then tell a server with none from one that did not answer. Nothing is then started, moved or stopped, and no member is reported, running or not. A scene does this for each of its groups.
  - If it cannot list its sessions in time, a group launch with a layout is refused outright.
  - A server with no session at all (`exit-empty off`) has not failed: tmux refuses `list-panes -a` there with "no current target", which is taken as no panes once `list-sessions` has also answered with none; if it then names a session, the panes are listed once more.
  - If the server exits after a launch has listed a `cpsm-*` session on it and before its panes are listed, and no legacy server answers, the connection then being checked is refused and is not started; in a group with a layout that is the whole group. A group without a layout goes on with its other members, each checked for itself. The next launch starts what was refused.
- CPSM's environment is pushed only to the dedicated server. A pane added to a legacy session gets that server's environment: CPSM sets no environment variable on a legacy server.
- Known issue (older than this work): in live mode the screen map passes its own `__pane_N` serials to the pane drag handler, which expects tmux pane ids, so dragging one pane onto another does not reach tmux.
- On a legacy server CPSM kills a pane or session only on an explicit user action (stop, reconnect, kill pane, remove pane, or a drop that replaces a pane). Apart from such an action it kills only: a bare pane that a failing operation had just made there (see "No empty panes left by a failure"); the unused first shell of a window that a layout launch has just added there; and, with scope isolation, a pane it has just respawned there whose process has already exited and which the pane's `remain-on-exit` setting would not have kept (tmux itself would have closed it). The dead-pane reaper leaves legacy panes in place.
- Attach: `tmux -L <socket> attach -t =<session>:`, with the socket that owns the session.

#### Memory caps and OOM reporting (Linux)

- `cpsm.slice` (`MemoryMax` about 65% of RAM, `MemorySwapMax` 3/8 of RAM, `ManagedOOMSwap=kill`, `ManagedOOMMemoryPressure=kill`, `ManagedOOMMemoryPressureLimit=80%`) is written to the user unit directory at startup (GUI and CLI) when isolation works, followed by `daemon-reload` only if it changed. A file without CPSM's header and matching hash is the user's: it is left alone with a warning.
- Session caps come from `settings.session_memory_max_mb` / `session_swap_max_mb`, else from RAM. `MemoryHigh` is never set.
- Each poll reads the cgroup and `memory.events` of every launcher pane. A pane on CPSM's own server, launched by CPSM, that is outside a `cpsm-session-*.scope` for 3 s or more is flagged like a dropped connection.
- Sessions on a legacy server (`~<n>` pane ids), moved or not, were started before the upgrade. They are never flagged for that: they keep their real status, with a separate mark (sidebar `ⓘ`, a line on the screen map tile) and the tooltip "not isolated (started before upgrade)". Running ones are never interrupted. The reason a session is not isolated is logged once per session.
- "Killed for memory" is recorded per connection from `memory.events` `oom_kill`, from the user journal's OOM lines (the only trace once a scope is collected; only the user manager's own entries are read, matched on the fields journald sets itself: `_TRANSPORT=journal`, `_SYSTEMD_USER_UNIT=init.scope`, `_COMM=systemd`), or from a claude launcher pane dead with status 137. It outlives the pane and is cleared by the connection's next successful launch, or by "Clear memory warning" in the connection's or tile's context menu, which does nothing to the session. This state is held in memory only: after CPSM restarts, the warning of a session that has ended is gone (unless its dead pane is still there with status 137), and a session still running whose scope counts an `oom_kill` above zero shows the warning again, even if it was cleared before. A later error or drop is shown instead of it, and the kill stays in the tooltip. A dead pane counts as the kill itself only with exit status 137 or signal 9 (`#{pane_dead_signal}`, tmux 3.3+). Where tmux reports neither status nor signal, as before 3.3, any such death still shows as "Killed for memory". `Result=oom-kill` is never set for these scopes (`SESSION-SCOPE-PROBE.md`).
- `claude-local` and `claude-remote` exit 137 without the `[r/s/q]` prompt after status 137, unless a readable `oom_kill` counter shows no kill. The remote helper does the same instead of dropping to a shell, and tells the launching side with exit status 86; a 137 from `ssh` itself keeps the prompt, and nothing done in the fallback shell can produce 86.
- Known limit: if a subprocess of claude was OOM-killed and claude is later ended with SIGKILL for another reason in the same run, the launcher cannot tell the two apart and takes it for an OOM kill.
- Known limit: where claude runs without a scope of its own on a remote host, and the helper's shell is OOM-killed together with it, no 86 is sent and no OOM kill is reported; the launcher shows a failed connection. With the scope (below) the helper is outside it and reports the kill.
- Known limit: in the plain `sudo -i` fallback, `sudo` may put claude in a logind session scope of its own, where the launcher's counter does not see the kill.
- Windows CPSM adds to a session after window 0 get `remain-on-exit failed` (tmux 3.2 or later), so that a launcher exit status of 137 is seen before the pane goes. Pane options are not changed. A window made by dragging a pane out of another does not get it; there the counter or journal is the evidence. tmux 3.4 can show a pane dead before it has reaped it, with no status or signal: a listing that finds one runs `run-shell true` and lists once more, and the reaper leaves such a pane until its status shows or for four passes (removing it on the fifth, about 12 s later). Such dead panes are removed by the GUI's reaper; with CLI-only use they stay until the GUI next runs or the session is stopped.
- The server unit's `memory.current` above 64 MB raises an alert. inotify watch usage is logged at GUI startup when scope isolation is available (a warning from 80% of `fs.inotify.max_user_watches`).

#### Sessions run as another user (`claude-local` with `sudo_user`, Linux)

- Only the target changes into `project_folder`, on both paths below; the launching user need not be able to enter it. A relative folder is under the target's home. If the target cannot enter it, the launcher prints `ERROR: Cannot cd to …` and does not start claude. A leading `~` or `~name` is expanded (`~` is the target's home). `[s]hell` at the reconnect prompt is still the launching user's shell: it starts in the folder if that user can enter it, else where the launcher is, with a note.
- When CPSM isolates sessions, the launcher uses the target's own service manager if `loginctl show-user` reports `Linger=yes`, `user@<uid>.service` is active and the login shell is `bash`, `sh`, `dash`, `zsh` or `ksh`: `sudo -u <user> -H <login shell> -c …`, which starts that shell again as a login shell, goes to the target's home, exports `XDG_RUNTIME_DIR=/run/user/<uid>`, probes `systemd-run --user --scope`, then runs claude in `cpsm-session-<id>-…scope` in that manager's `cpsm.slice` with the session caps and `OOMPolicy=continue`. Folder, options and names are passed as positional arguments. It is one `sudo` call, and runs the same program with the same leading `-c` as `sudo -i`.
- `sudo -i` builds a new environment whatever sudoers says, but plain `sudo -u` passes the caller's on under `Defaults !env_reset`. The launcher therefore starts that one `sudo` under `env -i` with only `SHELL` (the target's), `DISPLAY`, `PATH`, `TERM`, `LANG`, `LANGUAGE`, `LC_*`, `LINGUAS`, `TZ` and the other default `env_keep`/`env_check` names, so no other exported variable (API keys, agent sockets) reaches the target. Known difference: names a site adds to `env_keep` reach the session through `sudo -i` only.
- Otherwise it runs `sudo -u <user> -i` inside the launching-side scope, prints why, and the UI shows "charged to the launching user". `sudo -i` joins the command into one string for the target's login shell and puts a backslash before every character except letters, digits, `_`, `-` and `$` (sudo(8)), so a plain `$1` is expanded by that login shell, where it is empty. The script therefore uses only `${..}` and `$(..)`, has no newline, and receives the folder and options base64-encoded. Releases up to 0.3.0 used `$1` and `$2`, so the target ran `cd "" && claude`: with bash 5.2 or older claude started in the target's home without its options, and with bash 5.3 or newer `cd ""` fails and claude did not start (`docs/SESSION-SCOPE-ISOLATION.md`).
- Known limit: a sudoers rule pinned to particular arguments after `-c` (rather than `<shell> -c *`) refuses the lingered call. `sudo`'s error is shown and there is no fallback: a refusal exits 1 like claude itself can, and where `sudo` asks for a password it has already asked before refusing.
- CPSM never runs `loginctl enable-linger`. If the manager is active but refuses the scope, the fallback runs `sudo` a second time, which asks again only where `sudo` caches no credentials.
- The launcher reports where the session went in the pane option `@cpsm_run_as` (`<pid>:launching` or `<pid>:<uid>:<unit>`), believed only when `<pid>` is the pane's process. CPSM reads the target scope's `memory.events` through cgroupfs.
- Not done or observed there: no `cpsm.slice` file is written for the target user (so no aggregate cap beyond that user's own slice), their journal is not read (a kill that ends the scope between polls shows only through exit status 137), and the server-memory and placement checks do not cover the target scope.

#### Remote sessions (`claude-remote`)

- The helper runs claude as `systemd-run --user --scope --quiet --collect --slice=cpsm.slice -p OOMPolicy=continue` with no memory caps, only when `claude` resolves to a file, `systemd-run` exists and a probe scope starts; otherwise unwrapped. An unset `XDG_RUNTIME_DIR` (as after `su -`) defaults to `/run/user/<uid>` for that call.
- A shell inside the scope judges a SIGKILL from the scope's counter: 86 for an OOM kill, 87 for any other; the helper, outside the scope, maps them to the 86 / 137 protocol above.
- Every value on the `ssh` command line is single-quoted for the remote login shell, and the `su -c` command once more. A leading `~` or `~name` in `project_folder` is expanded by the helper; `$VAR` in it is not.

### 7.3 itmux (Windows): tmux-compatible; pixel vs cell geometry; sockets via named pipes.

### 7.4 PSMUX (PowerShell): cmdlet-driven via `pwsh -NoProfile -Command`; JSON output.

### 7.5 Normalization: abstract (session, window, pane) tuples; BackendCapabilities probed at startup.

### 7.6 Launcher Script Lifecycle

Render template → write `cpsm-launcher-<id>-<random>.sh` in the system temp directory (0700 perms Linux; `%TEMP%` on Windows) → `respawn-pane -k -t <target> "bash <path>"`, with `<path>` shell-quoted (on Windows too: tmux runs the command with `sh` there); script text is never passed to tmux or typed with `send-keys` → script handles its lifecycle. Launcher files are owner-only. CPSM deletes one after it has ended the pane or given it another command by: stopping a session or group; reaping a dead pane (which includes a clean exit in a session's first window); or launching or reconnecting a connection, group or scene. The layout controller's pane operations (drop over, Shift+drag out, clear after a swap, remove, kill) do the same, but the screen map does not currently reach them with a tmux pane: it names panes by canvas ids (`__pane_N`) and its remove and kill menu entries are not connected. The file is kept if a pane still names it or the panes of every server cannot be listed. Files also stay in the temp directory when tmux closes a pane by itself (a clean exit in a later window), when something outside CPSM ends it, for dead panes on the previously used server, after a launch that fails once its file is written, and always on PSMUX, whose pane listing has no start command.

Internal templates: claude-remote.sh, claude-local.sh, ssh-shell.sh, local-shell.sh (user-editable), _placeholder.sh (read-only display).

#### 7.6.1 Remote helper permissions (claude-remote)

`claude-remote` additionally uploads a helper to `/tmp/cpsm-remote-<conn_id>.sh`
**on the target host**. That host's `/tmp` is world-writable and shared with
every other account on it, and the helper names the project folder and the
claude options, so it must never be readable by "other".

End state: **owner = the SSH login user, group = `sudo_user`, mode 0750.** The
sudo account reaches the helper through the GROUP bit; leaving the group as the
SSH user's own would make 0750 unusable and is why the group is retargeted
rather than the world bits opened.

Group selection, in order:

1. the group NAMED for `sudo_user` (the usual per-user-group layout);
2. failing that, `sudo_user`'s primary group (`id -gn`);
3. failing that, a POSIX ACL (`setfacl -m u:<sudo_user>:r-x`) — which any file
   OWNER may set without privileges, covering an unprivileged SSH user that
   cannot `chgrp` into a foreign group;
4. failing all three, abort with a message. **No path widens the mode back to
   `o+rx`**: a failed launch is recoverable, a world-readable helper on a
   shared host is not. The launcher removes the helper rather than running one
   it could not lock down.

The upload window is closed as well as the final mode: the helper is
pre-created empty under `umask 077` before `scp`, which does not chmod an
existing file, so it is never briefly world-readable between landing and being
secured. The local staging copy is 0600 — it is only ever read, never executed
locally.

When `sudo_user` is empty there is no privilege drop, so mode 0750 with the SSH
user's own group is sufficient and no group retargeting happens.

Note the group retargeting also grants access to any existing SECONDARY members
of that group (e.g. a `cur` group that already contains `nginx`). That is
inherent to "group = the sudo account" and is still a large narrowing from
world-readable, but it is not zero group exposure.

`{{...}}` mustache: any connection field, `env.KEY`, `field|default` fallback.

## 8. Cross-Platform

Detection via `sys.platform`. Multiplexer auto-discovery: Linux=tmux only; Windows=itmux→PSMUX→WSL-tmux (advisory).

Paths via pathlib.Path. Config: $XDG_CONFIG_HOME/cpsm/.cpsm.yaml or %APPDATA%\cpsm\.cpsm.yaml; ~/.cpsm.yaml fallback. Local project_folder validated as dir at save; remote validated at launch. The built-in launchers expand a leading `~` or `~name` in project_folder (not `$VAR`), and if the folder cannot be entered they print a message naming it and start nothing.

Terminal launcher with geometry: wezterm/alacritty/kitty/konsole/xterm/gnome-terminal (via wmctrl fallback) on Linux; wt.exe/pwsh on Windows.

Quoting: shlex.quote (POSIX), subprocess.list2cmdline (Windows), PowerShellQuoter (PSMUX).

A Cygwin or MSYS2 tmux or itmux on Windows splits its command line itself, so it is quoted for that runtime (`cpsm/platform/cygwin_cmdline.py`). Which kind an executable is comes from the runtime DLL beside it or named inside it (a Scoop `.shim` is followed), not from its name; one that cannot be examined counts as Cygwin. A native `tmux.exe` gets `list2cmdline` quoting and no `noglob`.

A terminal emulator builds the command line of the tmux it starts itself, each its own way. Alacritty joins the words with spaces and quotes nothing, so CPSM gives it every word, the program's path included, already quoted for a Cygwin or native program. WezTerm quotes by the Microsoft rules, so a native program gets the words as they are, and for a Cygwin one the quoting it needs is carried inside each argument; what cannot survive that (listed in `wezterm_command`) is refused and the user is told why. A UNC argument with a space or wildcard also needs `noglob` to reach the child: Alacritty passes CPSM's on unless its `[env]` settings replace the variable; WezTerm replaces it with an `MSYS` or `CYGWIN` value saved in Windows, and CPSM refuses when such a value lacks `noglob`. `wt` is not implemented. How Cygwin, Alacritty, WezTerm and a native `tmux.exe` read what they are given is taken from their source and modelled in the tests; the quoting described here has not been run on Windows.

**Command length.** Two limits apply; for a tmux command, tmux's is the one reached first.

- **tmux, every platform: 16364 bytes** for the words of one command (subcommand and arguments, UTF-8, each with a NUL; not the program name or socket flags). A client sends them in one message of `MAX_IMSGSIZE` (16384, `compat/imsg.h`) less a 16-byte header and the 4-byte argument count (`client.c`; the same in tmux 3.4, 3.5a, 3.6a, 3.7 and 3.7b). Measured with tmux 3.4 on Linux: up to 16364 runs, 16365 to 16380 answers "failed to send command", 16381 and more "command too long". CPSM reports either as the command being too long, without quoting it; tmux did not send that command to its server, so the command changed nothing.
- **Windows: 32766 UTF-16 units** for a whole command line (`CreateProcessW`: 32767 with the final NUL). That figure is from Microsoft's documentation and has not been run on Windows. For what CPSM runs through `ProcessRunner`, and for WezTerm and Alacritty, a longer one is refused before anything runs, with the length and the limit.
- **Cygwin and MSYS2 add no lower limit** for a program started by a native one: the runtime splits `GetCommandLineW()` without a length test (`winsup/cygwin/dcrt0.cc`; Cygwin 3.5.4 and msys2-runtime `msys2-3.5.4`). `ARG_MAX` 32000 (`include/cygwin/limits.h`) is not tested there or in `spawn.cc`, and `sysconf(_SC_ARG_MAX)` answers -1. This is read from source and has not been run on Windows.

What CPSM builds that can reach them: a `tmux_window_name` of about 16 kB, which only a hand-edited document can hold (`new-window -n`); a layout launch then reports an error, which the GUI and the CLI show even when no connection had to start, and marks as not launched those of the viewport's connections that still needed starting. A running pane stays as it is. A session or window that cannot be created for any other reason is reported the same way. Connection, group and viewport ids are at most 63 characters, a pane command is `bash <launcher>` with at most a 200-character scope description, and the environment goes to `source-file -` on stdin. `custom_layout_string` is unbounded too, but a loaded viewport with panes always has a split tree, which is used instead. A connection's name, and a group's name (in the title of each monitor's terminal), are titles given to Alacritty and are not length-limited, so one of about 32 kB reaches the Windows limit. Alacritty is then not started, and if no other terminal opens the result says why.

Line endings: write \n; tolerate \r\n.

SSH binary: OpenSSH preferred, plink Windows fallback. ssh-copy-id with manual fallback for Windows.

Subprocess: text=True, encoding="utf-8", errors="replace". Windows: CREATE_NO_WINDOW for background.

## 9. Implementation Notes

### 9.1 Library Stack

PySide6 ≥ 6.6, ruamel.yaml ≥ 0.18, pydantic ≥ 2.5, cryptography ≥ 42.0, keyring ≥ 24.0, subprocess+system ssh, wmctrl/python-xlib (Linux fallback), PyInstaller, AppImage, WiX MSI, pytest, pytest-qt, pytest-mock, Selenium.

### 9.2 Security

- Private keys never in YAML — paths only.
- Passphrases via OS keychain (`keyring://cpsm/<key_id>`) — libsecret/Credential Manager/Keychain.
- No plaintext passwords. Deploy-key dialog zeros buffer after use.
- known_hosts: respect ~/.ssh/known_hosts; strict mode adds StrictHostKeyChecking=yes; mismatches surface dedicated dialog.
- Refuse private keys with perms > 0600 (Linux) or non-owner-accessible (Windows).
- Logging redaction filter for keys/tokens/passwords.
- Config file 0600 (Linux) or owner-only ACL (Windows pywin32).
- Remote helper scripts uploaded by `claude-remote` are 0750 with the group set to `sudo_user` — never world-readable (see §7.6.1).
- Local profiles never invoke ssh/scp/plink (platform-layer guard).
- No telemetry.

### 9.3 UTF-8 Everywhere

All file I/O encoding="utf-8". subprocess text=True, encoding="utf-8", errors="replace". Qt: QStringConverter.Utf8. yaml.encoding = "utf-8". `# -*- coding: utf-8 -*-` header at top of every module.

### 9.4 Errors

Three-tier: Recoverable → Result[T,E] → toast; User-actionable → modal with remediation; Fatal → sys.excepthook + Qt handler → "Report Issue" dialog. Subprocess failures include exit code, last 2KB stderr, redacted command.

### 9.5 Logging

Rotating file `<config_dir>/logs/cpsm.log`, 5MB × 5. Default INFO. Per-module level. JSON option. Qt warnings via qInstallMessageHandler.

### 9.6 Testing

| Layer | Approach | Target |
|---|---|---|
| Schema | pytest + ruamel round-trip; discriminated-union per profile; null connection_id round-trip | 95% |
| Importer | pytest fixtures from real `.claude-projects.yaml` examples | 95% |
| Services | pytest mocked backends | 90% |
| TemplateService | snapshot tests per template | 95% |
| Drop-targeting logic | per-zone resolution unit tests | 95% |
| Split-and-lock invariant | every add gesture leaves tmux_layout=custom + non-null custom_layout_string | 100% |
| Empty-slot lifecycle | remove → placeholder same geometry; re-add → string unchanged | 100% |
| Backends | contract tests against real tmux (Linux CI), itmux (Windows CI) | 80% |
| UI widgets | pytest-qt; per-profile field visibility | 75% |
| Multi-group screen-map | synthetic QScreen mocks; visual regression | scenario |
| Drag-drop hover | pytest-qt + QTest.mouseMove through zones | scenario |
| E2E | Selenium Qt driver, Linux + Windows CI | scenario |

CI lint: every interactive widget has setObjectName().

### 9.7 Packaging

Linux: PyInstaller one-folder → AppImage, `.deb` and `.rpm` (the packages install the one-folder dist under /opt/cpsm with /usr/bin/cpsm). Also `pip install cpsm`. Targets: Ubuntu 22.04+, Fedora 38+, Debian 12+.
Windows: PyInstaller one-folder → WiX MSI. Code-signed. Installs to %LOCALAPPDATA%\Programs\cpsm.

### 9.9 Out of Scope (v1)

Mobile/web/remote control; built-in terminal emulator; recording/replay; team config sync; SSH password auth; auto-update; macOS as primary; cross-host synchronize-panes; WSL-tmux first-class; multi-way pane rotation.

## 10. Acceptance Criteria

1. First-run Welcome (Import/Empty/Open); import never modifies source.
2. Load/edit/validate/save .cpsm.yaml with comment preservation.
3. Re-import three-way merge.
4. All 5 launch_profiles end-to-end.
5. Profile-conditional schema rejection.
6. Profile-switch confirms before clearing forbidden fields.
7. All 3 backends pass shared contract tests including set_window_option remain-on-exit, split_pane(before=True).
8. Every dialog/widget has stable objectName + accessible names.
9. Sidebar profile icons; mixed-profile groups render/launch.
10. Screen map = OS-detected layout; updates on hot-plug.
11. Multi-group preview: color overlay, edit-target lock, conflict hatch, per-group save/revert.
12. Viewport drag updates geometry_pct; live mode repositions terminals when supported.
13. Every gesture in §6.7 produces correct tmux command.
14. Drop targeting per §6.6 (edges, center popup, empty-slot silent respawn, modifiers).
15. Split-and-lock invariant: every add captures layout, sets custom + custom_layout_string.
16. Removal preserves geometry by default; layout_preserve_on_remove=false reverts.
17. Drop on empty-slot uses respawn-pane, layout string byte-stable.
18. Same-window pane drop = swap-pane, content swap, geometry unchanged.
19. Drop into full window splits target only.
20. Connections appear under multiple groups in sidebar.
21. Same connection from two groups reuses cpsm-<connection_id> (shared); per-group opts out.
22. Key gen/deploy/keychain works on Linux + Windows.
23. Group launches report per-member status; scenes apply on_conflict; null-id panes spawn _placeholder.sh.
24. Dead panes detected within 2× poll interval; in-pane [r/s/q] for claude-*; GUI Reconnect for all profiles.
25. Auto-reconnect honors backoff/max-attempts; clean exits don't auto-reconnect by default.
26. dlg_launcher_templates exposes built-ins with Restore Default.
27. Local profiles never invoke ssh/scp/plink (integration test asserts).
28. AppImage, `.deb` and `.rpm` smoke tests pass in CI (MSI when enabled).
29. Coverage targets met.
30. No private key/password/passphrase in YAML, logs, or process arguments.
