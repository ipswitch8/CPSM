# Session scope probe — what systemd actually does

Date: 2026-12-28. Versions: systemd 256 (256.5-2ubuntu3.3), tmux 3.4, Linux 6.11.
Companion to `SESSION-SCOPE-ISOLATION.md`. Later phases should rely on this note
where the two differ.

## Result=oom-kill is NOT produced for session scopes

With `--scope -p OOMPolicy=continue`, which session scopes use, **systemd never
records `Result=oom-kill`**. When a child is OOM-killed and the parent survives,
this held with and without `--collect`. When the killed process was the only one
in the scope, it was tried with `--collect` only.

Consequences for tile reporting:

- `systemctl --user show -p Result` cannot be used. It also prints
  `Result=success` for a unit that is no longer loaded or never existed, so it
  must never be read without checking `LoadState`.
- The `[r/s/q]` loop exiting after an OOM kill does **not** make the scope record
  `oom-kill`.
- The evidence that does remain is the journal line, which persists after the
  unit is gone and carries the unit name (and so the connection id):

  ```
  <unit>.scope: A process of this unit has been killed by the OOM killer.
  ```

  In `journalctl --user -o json` it has `USER_UNIT=<unit>.scope` and
  `MESSAGE_ID=fe6faa94e7774663a0da52717891d8ef`.

`Result=oom-kill` appears only with `OOMPolicy=stop`, which tears the whole
session down on any OOM kill and is what R3 rules out. Even then, `systemctl
show` keeps it only without `--collect` (the unit stays `failed`); with
`--collect` it survives only as `Failed with result 'oom-kill'` in the journal.

## Method

Each probe unit was a transient scope with `MemoryMax=64M` and
`MemorySwapMax=0`. The allocating process first confirmed both values with
`systemctl --user show`, refused to run otherwise, and had a 256 MB ceiling of
its own.

```
systemd-run --user --scope --quiet [--collect] --unit=cpsm-probe-<random> \
    -p MemoryMax=64M -p MemorySwapMax=0 -p OOMPolicy=continue \
    -- bash parent.sh      # runs the allocator, reports its status, sleeps
```

## Observed

| OOMPolicy | --collect | In the scope | While running | After exit | Journal |
|---|---|---|---|---|---|
| continue | yes | parent + hog | `active`/`running`, `Result=success`, `MemoryPeak=67108864` | unit not loaded | "A process of this unit has been killed by the OOM killer." |
| continue | no | parent + hog | same | unit not loaded | same |
| continue | yes | hog only | — | unit not loaded | same, no "Failed" line |
| stop | yes | parent + hog | — | unit not loaded; parent terminated (status 143) | kill line, then `Failed with result 'oom-kill'.` |
| stop | yes | hog only | — | unit not loaded | kill line, then `Failed with result 'oom-kill'.` |
| stop | no | hog only | — | `loaded`/`failed`, `Result=oom-kill` until `reset-failed` | kill line, then `Failed with result 'oom-kill'.` |

- Under `continue`, the hog ended with status 137, the parent in the same scope
  kept running, and `systemd-run` returned the parent's own exit status (0 and 1
  were both tried). When the hog was the only process, the status was 137.
- **`memory.events` counts the kill.** A separate run (same versions, same
  64 MB / no-swap cap, `OOMPolicy=continue`, `--collect`, parent shell plus
  hog) read the scope's own `memory.events` from inside the scope before and
  after the hog was killed:

  | Counter | Before | After |
  |---|---|---|
  | `oom` | 0 | 1 |
  | `oom_kill` | 0 | 1 |
  | `oom_group_kill` | 0 | 0 |
  | `max` | 0 | 35 |

  The hog exited 137, the parent shell kept running, `systemd-run` returned 0,
  the journal had the OOM-killer line above, and no unit was left afterwards.
  So a process still inside the scope can tell an OOM kill (`oom_kill` went up)
  from a plain `kill -9`, which also gives status 137 but, not being the OOM
  killer, should leave `oom_kill` alone (not run as a separate probe). The count is
  gone with the scope, so after exit the journal line is the only evidence.

## Other behaviour

| Case | Result |
|---|---|
| Unsupported property | exit 1, `Unknown assignment: NoSuchProperty=1` |
| No user bus | exit 1, `Failed to connect to bus: No such file or directory` |
| Unit name already in use | exit 1, `Failed to start transient scope unit: Unit <unit> was already loaded or has a fragment file.` |
| `$VAR`, `${X}`, `%h`, `$$` in the argv of a `--scope` command | passed through unchanged |
| `%h %% %n` in `--description` of a transient scope | shown verbatim; not expanded. CPSM still doubles `%`, so a doubled sign is visible in unit listings |
| Newline in `--description` | accepted, but shown as `[unprintable]` |

## tmux can pull a pane back out of its scope

tmux moves every new pane into `tmux-spawn-<uuid>.scope` by asking the user
manager for a transient scope, and does not wait for that job. A pane command
that runs `systemd-run` at once can have its own job run **first**; tmux's job
then moves the pane back into `tmux-spawn-*`, leaving it uncapped by CPSM. The
pane was confirmed inside `cpsm-session-*.scope` and was found in
`tmux-spawn-*.scope` two seconds later.

With the wait removed, the integration test
`test_new_session_split_and_respawn_panes_land_in_their_scope` (63 launches)
failed in 10 of 10 runs. So CPSM's pane command first waits until the pane's
shell is no longer in the tmux server's cgroup, and only then calls
`systemd-run` (`TMUX_SETTLE` in `cpsm/platform/scope_isolation.py`). The wait is
bounded at about 2 seconds, which is what every launch would cost on a tmux that
never moves panes.

This corrects R2's statement that it no longer matters whether tmux's own move
succeeds. Phase 3 (server as its own service) keeps the same wait valid, because
it compares the pane with whatever cgroup the server is in.

## Which service Type holds a tmux server

Date: 2026-12-29, same versions. Private sockets, uniquely named units in
`cpsm.slice` with the properties of R1 (`KillMode=process`, `OOMPolicy=continue`,
`MemoryMax=512M`, `MemorySwapMax=0`, `--collect`).

| Unit | ExecStart | Observed |
|---|---|---|
| default (`simple`), the form in R1 | `tmux new-session -d` | **Unusable.** The client is the main process, so the unit is `inactive` at once, although the server is still running. |
| `forking` | `tmux new-session -d` | `active`, `MainPID` is the server, socket answers when `systemd-run` returns. Needs a session. |
| `exec` | `tmux -D` | `active`, `MainPID` is the server, `exit-empty off` is forced and no session is needed. The socket does **not** answer yet when `systemd-run` returns. |
| `forking` | `tmux start-server ; set-option -s exit-empty off` | `active`, `MainPID` is the server, socket answers on return, no session needed. **Used.** |

Also observed:

- A server in its own service has the user manager as its parent, and its panes
  still move to `tmux-spawn-*.scope`.
- A second `systemd-run` with a unit name in use fails with "already loaded",
  which serialises server starts between processes. A second *unit name* on a
  socket that already has a server exits 0 and leaves no unit.
- With `exit-empty on`, ending the last session ends the server and the unit is
  collected. A socket file left behind does not stop the next start.
- `tmux -N` with no server fails with "no server running" and starts nothing.
- The service's environment is the user manager's, not the starter's.
- tmux 3.4 `join-pane` has no `-P`/`-F`.

## Moving an already running legacy server out of the GUI scope

Date: 2026-12-29, same versions. **It works.** The user manager's
`StartTransientUnit` method with a `PIDs` property (called with `busctl --user`)
moves running processes into a new scope without restarting them. The other
properties set were `Slice=cpsm.slice`, `CollectMode=inactive-or-failed` and
`OOMPolicy=continue`; the job mode was `fail`.

Method: in each of 5 rounds a throwaway server on a private socket was started
inside a throwaway `app-probetest-cpsm-*.scope`, with tmux cut off from the
user bus so that its pane stayed in that scope as well; server and pane were
then moved. All under `user-<uid>.slice/user@<uid>.service`.

| Check | Result (5/5 rounds) |
|---|---|
| Server cgroup | `app.slice/app-probetest-cpsm-*.scope` to `cpsm.slice/cpsm-probe-mv-server-*.scope` |
| Pane cgroup | same scope to `cpsm.slice/cpsm-probe-mv-pane-*.scope` |
| PIDs | unchanged |
| `send-keys` round trip in the moved pane | still worked |
| Units after `kill-server` | none left |
| Successful call | prints the path of the queued job |
| PID that had exited | `Call failed: Failed to set unit properties: No such process`, rc 1, nothing created |

The call only queues a job, so CPSM reads the cgroup back before counting a
move as done. Only the listed PIDs move, not their children, so the processes
under each pane are listed too. Memory already allocated stays charged to the
old cgroup (documented cgroup v2 behaviour, not measured here).
