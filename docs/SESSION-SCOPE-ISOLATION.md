# Session scope isolation — how CPSM must launch sessions

Status: design requirement (2026-12-28). Applies to the Linux backends (tmux and the
external-terminal launchers in `cpsm/platform/terminal_launcher.py`).

## Why this exists — the 2026-12-28 incident

At 03:59:20 every overnight Claude Code session on the workstation died at once, both
the desktop user (uid 1000) and a second local user (uid 1001). There was no reboot. From the journal:

```
systemd-oomd: Killed /user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-cpsm-5807.scope
  due to memory used (15.8G) / total (16.6G) and swap used (14.5G) / total (14.6G) being more than 95.00%
app-gnome-cpsm-5807.scope: Consumed 3w 3d 17h CPU time, 7.6G memory peak, 9G memory swap peak.
su[21933]: pam_unix(su-l:session): session closed for user <second-user>
```

The trigger was a single test process. A mutation run inside one session disabled an
expansion-budget guard and then fed the code a 2^60 doubling chain, which used about 9 GB
of swap in 52 seconds. The trigger is not what this document is about. The design problem
is that **one runaway child took down every session**, for two reasons:

1. **Everything shared one cgroup.** The CPSM GUI's own scope (`app-gnome-cpsm-<pid>.scope`)
   held the session workloads. Its 24 CPU-days of accounting is far more than a GUI uses.
   systemd-oomd kills a *whole cgroup*: it picks the cgroup using the most swap and kills
   every process in it. With one shared cgroup, "the cgroup that used the most swap" means
   "all sessions".
2. **The pty holders lived in that cgroup as well.** If a session's own processes sit in
   another cgroup, they still die when the process holding their terminal (the tmux server,
   or the terminal emulator) is killed, because SIGHUP follows. The second user's session ran in
   its own logind scope (`user-1001.slice/session-c2.scope`) and still died, because its
   `su -l` and its pty were owned by processes in CPSM's scope.

## Facts about the platform (verified on this machine, tmux 3.4)

| Behaviour | Verified by |
|---|---|
| A tmux **server** stays in the cgroup of whatever process started it. | Server started from `cgprobe-parent.scope` stayed in `cgprobe-parent.scope` |
| tmux moves each **pane** into its own `tmux-spawn-<uuid>.scope`, including `new-session`, `split-window` and `respawn-pane -k` panes. | All three probe panes landed in their own `tmux-spawn-*.scope` |
| That move is made by tmux over the user bus, and tmux reports nothing about it to its client. Whether it succeeded can only be seen in `/proc/<pane_pid>/cgroup`. Unsetting `DBUS_SESSION_BUS_ADDRESS` did **not** stop the move (sd-bus falls back to `$XDG_RUNTIME_DIR/bus`). Which failure kept the 2026-12-28 workloads in CPSM's scope could not be reconstructed after the fact, so treat the move as best-effort. | Probes above; the oomd accounting of the incident |
| An external terminal started with `Popen` (wezterm, alacritty, kitty, konsole, xterm) inherits **CPSM's scope**, along with everything that runs inside it. | Normal cgroup inheritance on `fork` |
| `gnome-terminal` is the exception: the window is created by `gnome-terminal-server` over D-Bus, and each tab gets its own `vte-spawn-*.scope`. | This root session runs in `app-org.gnome.Terminal.slice/vte-spawn-*.scope` |
| `su -l` / `sudo -i` to another user creates a logind session scope under **that user's** slice, but the pty stays with the launcher. | `session-c2.scope` under `user-1001.slice` died when its `su` parent died |
| systemd cannot track a scope it has no inotify watch for. The scope then stays "active running" after it is empty. | 10 empty `tmux-spawn-*` scopes left over; journal "Failed to add … inotify watch … No space left on device". The per-user limit has since been raised to 524288 (`/etc/sysctl.d/99-inotify.conf`). |

## Requirements

### R1. The tmux server must not live in the GUI's scope

Start the server as its own transient **service**, not as a child of the GUI:

```bash
systemd-run --user --unit=cpsm-tmux-<socket-name> --slice=cpsm.slice \
    --property=KillMode=process --property=OOMPolicy=continue \
    --collect --quiet \
    tmux -S "$SOCKET" new-session -d -s cpsm-bootstrap 'sleep infinity'
```

> Note: the unit form above is the original recommendation and does not work as written. See
> [SESSION-SCOPE-PROBE.md](SESSION-SCOPE-PROBE.md) for the measured finding and the form used.

- **Does the server just become the new single target?** No, as long as R2 holds. cgroup v2
  charges memory and swap to the cgroup a process is *in*, not to its parent process. Measured
  2026-12-28: a pane holding 400 MB was charged 401 MB in its `tmux-spawn-*.scope`, while the
  server's cgroup read 5 MB. systemd-oomd ranks **leaf** cgroups. The incident's candidate
  list was individual scopes and services, never `app.slice`. So oomd picks the runaway
  session's scope, and the server, with almost no memory charged, is never the biggest.
- **The one way it *would* become the target:** a pane that was never moved out of the
  server's cgroup (tmux's move failed, or a launch bypassed R2). That pane's memory is then
  charged to the server unit, and an oomd kill there SIGHUPs every session: the incident
  again, one level down. The defences are structural, because
  `ManagedOOMPreference=avoid|omit` **is ignored for swap-based kills of user-owned
  cgroups** (systemd.resource-control(5)), so the server cannot simply be marked "avoid":
  1. R2 wrapping plus the R6 placement check, so no workload runs in the server's cgroup.
  2. Hard-cap the server unit: add `--property=MemoryMax=512M --property=MemorySwapMax=0` to
     the command above. A misplaced runaway then hits the *kernel* limit inside the server
     cgroup, and the kernel kills the largest process there (the runaway, not the ~5 MB
     server) long before global swap reaches oomd's 90–95% threshold.
  3. Have CPSM's health check alert when the server unit's `memory.current` exceeds about
     64 MB. That is the signal that something is running where it shouldn't.
- If the server is already running, connect to it. Never start a second one from the GUI
  process.
- `KillMode=process` plus the panes' own scopes means stopping the service unit kills only
  the server. The pane scopes are cleaned up by systemd once they are empty.
- With this in place, closing, crashing or OOM-killing the GUI no longer touches any
  session. Restarting CPSM reattaches to the live server. This is also the behaviour users
  expect from a session manager.

### R2. Every session gets its own scope, explicitly — not by tmux's best effort

Wrap the launcher command of **every** session (claude-local, claude-remote, local-shell,
ssh-shell) in a named transient scope inside `cpsm.slice`:

```bash
systemd-run --user --scope --quiet --collect \
    --unit="cpsm-session-${CONNECTION_ID}-$(date +%s)" \
    --slice=cpsm.slice \
    --property=MemoryMax=6G --property=MemorySwapMax=2G \
    --property=OOMPolicy=continue \
    --description="CPSM session ${CONNECTION_ID}: ${PROJECT_FOLDER}" \
    -- bash "$RENDERED_LAUNCHER"
```

Put this in the pane command that CPSM hands to `new-session` / `split-window` /
`respawn-pane`, and in the argv given to each external terminal launcher. It does two jobs:

- It no longer matters whether tmux's own move succeeded. The scope is created by CPSM,
  and if `systemd-run` fails, CPSM sees the failure (see R6).
- External terminals get the same isolation as tmux panes. The terminal window stays in
  CPSM's scope, but the session runs in its own.

Use a stable, readable unit name: `cpsm-session-<connection-id>-<epoch>`. That makes
`systemctl --user status 'cpsm-session-*'` the operator's view, and lets CPSM query, stop
and account sessions by unit instead of by PID.

### R3. Cap each session, and the whole set, below physical memory

- **Per session** (`MemoryMax` / `MemorySwapMax` on the session scope): a runaway hits the
  *kernel* memory limit of its own cgroup first. The kernel then OOM-kills inside that
  cgroup only, typically the runaway process itself. That happens long before global swap
  reaches 95% and system-wide oomd steps in.
- **`OOMPolicy=continue`** on the session scope: after the kernel kills the runaway test,
  the scope (and the Claude process in it) keeps running. Under the default (`stop`)
  systemd would tear the whole session down because one tool subprocess was too big.
- **Aggregate** (`cpsm.slice`): install once as `~/.config/systemd/user/cpsm.slice`:

  ```ini
  [Slice]
  MemoryMax=10G
  MemorySwapMax=6G
  ManagedOOMSwap=kill
  ManagedOOMMemoryPressure=kill
  ManagedOOMMemoryPressureLimit=80%
  ```

  With per-session leaf scopes, oomd's "kill the cgroup with the most swap" picks the one
  bad session, not all of them.
- Expose the per-session values in CPSM settings (defaults: 6G memory, 2G swap). Pick
  defaults from the machine's RAM instead of hardcoding them: about 40% of RAM per session,
  and about 65% of RAM for the slice.
- **Never set `MemoryHigh` without `MemoryMax`.** A `MemoryHigh`-only cap throttles the
  session indefinitely (`mem_cgroup_handle_over_high`) instead of failing it. That was seen
  on this machine with `user-1001.slice` on 2026-12-02.

### R4. Sessions run as another user go through that user's manager

The `sudo_user` path in `claude-local.sh` (`sudo -u <user> -i …`), and the observed
`su -l <second-user>`, put the target user's processes in their own logind scope. The pty and the
`su`/`sudo` parent still belong to the launching user's tmux server, though, and the target
user's own slice caps are bypassed. Required order of preference:

1. **The target user's own user manager.** This needs `loginctl enable-linger <user>` once:
   ```bash
   sudo -u "$SUDO_USER" XDG_RUNTIME_DIR="/run/user/$(id -u "$SUDO_USER")" \
       systemd-run --user --scope --slice=cpsm.slice --unit="cpsm-session-…" \
       --property=MemoryMax=… --property=OOMPolicy=continue -- bash -ic 'cd "$1" && claude $2' -- …
   ```
   The session is then accounted to, capped by and OOM-handled within the *target* user's
   slice (for example `user-1001.slice`, which already has `MemoryMax=8G`).
2. If linger is not enabled, fall back to today's `sudo -i` path, but still wrap it in an
   R2 scope on the launching side. Show a warning in the UI that the session is charged to
   the launching user.

Either way, R1 still applies: the pty holder (the tmux server) must not be in the GUI's
scope.

### R5. Remote sessions

`claude-remote.sh` runs Claude on another host. Locally only `ssh` runs, so R2 still applies
locally (an `ssh` client is cheap, but a stuck one should not share fate with the GUI).
Isolation on the remote host is that host's concern. If CPSM's remote helper controls the
command, it should wrap `claude $2` in `systemd-run --user --scope` there as well whenever
`systemd-run` exists on the target.

### R6. Fail loudly, never silently fall back to a shared cgroup

- Probe at startup: `systemd-run --user --scope --quiet true`. If it fails (no user manager,
  no D-Bus, a non-systemd distro), show a persistent banner: *"Sessions are not isolated: one
  runaway session can take down all of them."* Then launch without wrapping. Do not hide
  this.
- After launching, verify placement: read `/proc/<pane_pid>/cgroup` and confirm it ends in
  `cpsm-session-*.scope`. A session whose pane landed anywhere else, and especially in
  `app-*-cpsm-*.scope`, is flagged in the UI the same way a dropped connection is.
  - Decision: this applies to panes CPSM launched on its own server. Sessions already
    running on the previously used server when CPSM was upgraded, moved or not, are not
    flagged this way and are never interrupted. They keep their real status and carry a
    separate mark, "not isolated (started before upgrade)".
- When a session scope ends with result `oom-kill`, which appears in
  `systemctl --user show -p Result <unit>` and the journal, show that on the session tile.
  That makes "killed for memory" distinguishable from "exited" and "connection dropped".

### R7. Leave no stale scopes

Use `--collect` on every transient unit, so units that ended in failure or OOM are garbage
collected instead of piling up. `--collect` does not help with an empty scope that still
shows "active": systemd does not think it has ended. There are two known ways to get one.

1. **inotify exhaustion** (see the table above). At GUI startup, when session isolation is
   available, CPSM logs `fs.inotify.max_user_watches` against current usage
   (`_report_inotify_in_background` in `cpsm/app.py`). It is a log line only; no window
   shows it.
2. **`respawn-pane -k` on a pane that has only just been created.** Every CPSM launch does
   this: `new-session` or `split-window`, then respawn at once. The `tmux-spawn-*` scope of
   the replaced placeholder process stays "active running" with `TasksCurrent=0` for good.
   How young is young depends on how busy the user manager is. Measured 2026-12-31 (tmux 3.4,
   systemd 256), empty scopes left by `respawn-pane -k` out of 20:

   | Delay from creating the pane to `respawn-pane -k` | Manager holding about 40,000 units | Quiet manager, plain server | Quiet manager, CPSM's service |
   |---|---|---|---|
   | none | not measured | 19 | 19 |
   | 2 ms | 20 | not measured | not measured |
   | 10 ms | 20 | 20 | 16 |
   | 50 ms | 20 | 0 | 0 |
   | 200 ms | 20 | not measured | not measured |
   | 300 ms | 1 | 0 | 0 |
   | 500 ms | 0 | not measured | not measured |

   Through CPSM's own calls on the quiet manager (split or new session, then respawn):

   - on a server CPSM does not manage the environment of (the previously used server), 20 of
     20 splits left a scope;
   - on CPSM's service, 0 of 20. The environment copy it makes before a respawn delays the
     respawn past the window there. That is timing, not protection: a busier manager widens
     the window.

   Other ways the first process of a young pane ends:

   | How it ended | Empty scopes left |
   |---|---|
   | `kill-pane`, or the process exiting by itself, the server staying up | 0 |
   | SIGHUP, wait for the pane to be dead, then `respawn-pane` | 0 |
   | the only pane exits by itself after 10 ms, so the server exits too | 10 of 10 |
   | the only pane exits by itself after 300 ms, so the server exits too | 0 of 10 |
   | `kill-server` right after `new-session` | 10 of 10 |
   | `kill-server` 100 ms or more after `new-session` | 0 |

   The journal had no inotify errors while this happened, and scopes of panes that lived
   longer were collected normally. Why systemd misses the event is not established.

   So after a `respawn-pane -k`, the backend looks for the scope tmux made for the replaced
   process (by the two pids in its description) and stops it if it has no tasks
   (`cpsm/platform/spawn_scopes.py`). A scope with any task is never stopped. It does not
   look when the replaced process already ran in its `cpsm-session-*` scope.

   This covers respawns made by CPSM only. A tool that does the same leaves its own behind.
   CPSM never runs `kill-server`, and it creates each pane with a shell that stays, so the cases
   in which the server exits matter to the test suite only.

A manager holding tens of thousands of these cannot create new scopes ("No space left on
device"); by 2026-12-31 about 62,000 had built up over three days of repeated test runs.
The test suite therefore gives its
tmux servers a `DBUS_SESSION_BUS_ADDRESS` with nothing behind it, so they create
no scopes (unsetting it is not enough, sd-bus falls back to `$XDG_RUNTIME_DIR/bus`). The
systemd integration tests opt back in with the `user_systemd` fixture, which also stops the
empty `tmux-spawn-*` scopes of exited servers that each of those tests leaves.

A slice is left behind in another way. systemd makes `cpsmitest<hex>.slice` when it is
asked to start a unit in it and keeps it until it is stopped, whether or not the unit
started. The OOM tests stopped it only after a successful probe, so a probe that failed
(with "No space left on device", above) skipped the test and left the slice. They now stop
it on every path from the probe on.

On Linux, `tests/scope_leaks.py` fails a run that leaves any of the following among the
units that appeared during it, and stops them:

| Unit | Caught when |
|---|---|
| `tmux-spawn-*.scope` | active with no tasks, and its tmux server has exited |
| `cpsm-*.scope`, `cpsm-*.service` | named `cpsm-tmux-cpsm-it-*`, `cpsm-tmux-cpsm-test-*`, `cpsm-session-itest-*`, `cpsm-session-cpsm-probe*` or `cpsm-probe-*`, in any state |
| `cpsm-*.scope` with any other name | active with no tasks |
| `cpsmitest<token><hex>.slice` | `<token>` is this run's own; in any state |

It stops no other unit: `cpsm.slice`, `app.slice` and user slices are never listed, and
another run's `cpsmitest` slices, and the units in them, are left alone. Test-named units
outside those slices are caught whichever run made them. A passing run is therefore not proof that no unit of
any kind was left. `tests/test_scope_leaks.py` checks this against a pretend user manager.

The same file fails a run if a `cpsm-launcher-*` file that the pytest process made with
`tempfile.mkstemp`, as the product does, is still in the system temp directory or `/tmp`
at the end. It deletes none. Files of another process, such as a CPSM in use beside the
run, are never blamed; a file that a process started by the tests writes there is not seen.
The suite points its own temp files at a directory that is removed with the run.

CPSM deletes a launcher file after one of these has ended its pane, or given the pane
another command:

- stopping a session or group;
- reaping a dead pane. This includes a clean exit in a session's first window, where tmux
  keeps the dead pane (`remain-on-exit on`), and a failed exit in a later one;
- launching or reconnecting a connection, group or scene, for every pane it respawns or
  kills.

The layout controller's own pane operations (dropping a connection over a pane, dragging a
pane out with Shift, clearing an exited pane after a swap, removing and killing a pane) do
the same. The screen map does not currently reach them with a tmux pane: it names panes by
canvas ids (`__pane_N`), and its "Remove from Layout" and "Kill Pane" menu entries are not
connected.

In each case the file is kept if a pane still names it, as after a move or a respawn with
the same launcher, or if the panes of every server cannot be listed.

These leave the file in the temp directory:

- a pane that tmux closes by itself, such as a clean exit in a later window or in a window
  you made;
- anything done outside CPSM, such as killing a pane or server with tmux;
- a dead pane on the previously used server, which CPSM does not reap;
- a launch that fails after its file was written;
- PSMUX, where nothing is deleted: its backend reads the `Get-PsmuxPane` cmdlet's output,
  which gives it no start command.

## Fixed: a `sudo_user` session started in that user's home

Reported: a `claude-local` connection with `sudo_user` and a project folder such as
`/home/alice/project/` started Claude in `/home/alice/` instead.

**Cause.** The launcher ran:

```bash
sudo -u "$_SUDO_USER" -i bash -ic 'cd "$1" && claude $2' -- "$_PROJECT_FOLDER" "$_CLAUDE_OPTIONS"
```

`sudo -i` hands the command to the target's login shell as one string, with a backslash
before every character except letters, digits, `_`, `-` and `$` (sudo(8)). `$1` and `$2`
were therefore expanded by that login shell, which has no arguments. The inner `bash` ran
`cd "" && claude`. What that does depends on the bash the target runs:

- **bash 5.2 or older:** `cd ""` succeeds without moving, so Claude started in the target's
  home directory, and the Claude options (including `--remote-control`) were lost. No error
  was shown.
- **bash 5.3 or newer:** `cd ""` fails with `cd: null directory`, so Claude did not start at
  all.

**Affected.** Every build from 0.2.0 up to and including 0.3.0 build `58504f8`, and later
development builds before commit `4d92293`. The line is in the launcher of the `v0.2.0`,
`v0.2.1` and `v0.3.0` tags. Builds that contain the fix can also report version 0.3.0, so
compare the build commit, not the version.

**Fix.** Commit `4d92293` replaced `$1`/`$2` with `${1}`/`${2}` and base64-encoded values,
and added the target-manager path, which does not use `sudo -i`. A later change also made
the target user, not the launching user, the only one to change into the folder. Before it,
a folder the launching user could not enter failed with `Cannot cd`.

`tests/services/test_sudo_remote_isolation.py` reproduces the bug with the released
launcher and a fake `sudo` that escapes as sudo(8) describes, with the fake target set to
each of the two `cd ""` behaviours. It has not been run against real `sudo`.

## Verification checklist (manual or automated)

1. Launch three sessions. Then `systemd-cgls --user-unit cpsm.slice` shows three
   `cpsm-session-*.scope` units and one `cpsm-tmux-*.service`, and **no** session process
   under `app-*-cpsm-*.scope`.
2. In one session run a capped memory hog, e.g.
   `python3 -c "b=[]; [b.append(bytearray(1<<26)) for _ in range(10**6)]"`.
   Expected: only that Python process is killed. The Claude process in the same scope and
   the other two sessions keep running, and the tile shows the OOM.
3. `kill -9` the CPSM GUI. Expected: all sessions keep running, and restarting CPSM
   reattaches to them.
4. Launch a `sudo_user` session with the target user lingered. Expected: its scope is under
   `user-<target-uid>.slice/user@<target-uid>.service/cpsm.slice`.
5. Disable the user bus for a test run, or run under a non-systemd init. Expected: the R6
   banner appears, and sessions still launch.

## Verification results

"Automated" tests in `tests/platform/` use real systemd and tmux (private
sockets, throwaway units) and ran, not skipped, on systemd 256 with tmux 3.4.
Tests elsewhere use fakes.

| # | Result |
|---|---|
| 1 | **Automated, in parts.** `test_new_session_split_and_respawn_panes_land_in_their_scope` (every pane ends in its `cpsm-session-*.scope` under `cpsm.slice`, over repeated launches) and `test_server_is_a_capped_service_that_outlives_its_starter` (the server is in its `cpsm-tmux-*.service` there). Not run: `systemd-cgls` with three sessions launched from the GUI. |
| 2 | **Automated, with two sessions and a 64 MB cap.** `test_only_the_hog_is_killed_and_the_kill_is_reported` (only the hog dies; its parent and the other session keep running; the kill is recorded) and `test_a_claude_oom_ends_the_launcher_and_outlives_the_pane` (the real launcher with a fake claude). The tile is covered with fakes by `tests/ui/test_oom_tile.py`. Not run: a real Claude process beside the hog. |
| 3 | **Automated with a stand-in for the GUI.** `test_killing_the_whole_scope_of_the_starter_leaves_sessions_running` sends SIGKILL to the whole scope of the process that started the server and a session; both survive and a new backend reattaches. Run without isolation the same test fails (the server dies). Not run: `kill -9` of the real GUI. |
| 4 | **Not run.** This machine has a second lingering account, but running it means using `sudo` to start processes in that account, which was not authorised. `tests/services/test_sudo_remote_isolation.py` runs the launcher against fake `sudo`, `systemd-run` and `loginctl`; they cannot show that the other user's manager accepts the scope, that the scope lands under `user-<uid>.slice`, or that CPSM can read its counters. |
| 5 | **Run live** with the user bus out of reach (`DBUS_SESSION_BUS_ADDRESS` unset, `XDG_RUNTIME_DIR` pointing nowhere), on a private tmux socket. Observed: `available: False`, reason `Failed to connect to bus: No such file or directory`, the warning "Sessions are not isolated: one runaway session can take down all of them.", a pane command without `systemd-run`, and the session pane alive. The GUI banner was not displayed live; `test_banner_shown_and_cannot_be_dismissed` and `test_failed_probe_starts_the_server_the_plain_way` cover it and the server. Not run: a non-systemd init. |

Also not run live: the remote helper on a real remote host, and either `sudo`
path with real `sudo`.

## Out of scope

- Limits *inside* a Claude session. For example, the harness that ran the mutation should
  have capped its own subprocess. CPSM's job is to make sure that when such a cap is
  missing, the damage stops at the session boundary.
- Windows (`psmux`) and `itmux` backends. Job Objects would be the equivalent there; they
  need a separate design.
