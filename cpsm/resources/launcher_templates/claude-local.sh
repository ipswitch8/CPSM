#!/bin/bash
# -*- coding: utf-8 -*-
# CPSM claude-local launcher template.
# Placeholders rendered by TemplateService.render() before execution.
# All placeholder values are shlex.quote'd by the renderer (safe_render=True).
#
# Placeholders:
#   project_folder  — local directory to cd into
#   claude_options  — (optional) options to pass to claude
#   sudo_user       — (optional) if non-empty, run claude as this user via sudo -u ... -i
set -o pipefail

_PROJECT_FOLDER={{project_folder}}
_CLAUDE_OPTIONS={{claude_options|}}
_SUDO_USER={{sudo_user|}}

_connect() {
    cd "${_PROJECT_FOLDER}" || {
        echo "ERROR: Cannot cd to ${_PROJECT_FOLDER}"
        return 1
    }

    # Run claude as a child process (NOT exec) so control returns to the [r/s/q] loop on exit.
    # The single-quoted bash -ic body uses $1/$2 as positional argv so the values
    # are never re-parsed by a second shell layer — no injection possible.
    if [ -n "${_SUDO_USER}" ]; then
        sudo -u "${_SUDO_USER}" -i bash -ic 'cd "$1" && claude $2' -- \
            "${_PROJECT_FOLDER}" "${_CLAUDE_OPTIONS}"
    else
        claude ${_CLAUDE_OPTIONS}
    fi
}

# Where the kernel's OOM-kill counter for this shell's cgroup is read from.
_PROC_CGROUP=/proc/self/cgroup
_CGROUP_ROOT=/sys/fs/cgroup

# Print that counter; print nothing where it cannot be read.
_oom_kills() {
    local line path="" name value
    [ -r "${_PROC_CGROUP}" ] || return 0
    while IFS= read -r line; do
        case "${line}" in 0::*) path="${line#0::}" ;; esac
    done < "${_PROC_CGROUP}"
    [ -n "${path}" ] && [ -r "${_CGROUP_ROOT}${path}/memory.events" ] || return 0
    while read -r name value; do
        if [ "${name}" = "oom_kill" ]; then echo "${value}"; fi
    done < "${_CGROUP_ROOT}${path}/memory.events"
}

# $1 = exit status, $2 = the counter before the run.  True for status 137
# (SIGKILL) unless a readable counter shows that the OOM killer did nothing.
_was_oom_kill() {
    local after
    [ "$1" -eq 137 ] || return 1
    after=$(_oom_kills)
    [ -z "$2" ] || [ -z "${after}" ] || [ "${after}" -gt "$2" ]
}

# [r/s/q] reconnect loop — mirrors claude-multi-manager.sh
# Not offered after an OOM kill: the launcher exits with 137 so that the tile
# can show "killed for memory".
while true; do
    _oom_before=$(_oom_kills)
    _connect
    _result=$?

    echo ""
    if _was_oom_kill "${_result}" "${_oom_before}"; then
        echo "Claude was killed by the out-of-memory killer (exit: 137)."
        exit 137
    fi
    if [ "${_result}" -eq 0 ]; then
        echo "Session ended normally"
    else
        echo "Connection failed (exit: ${_result})"
    fi

    echo -n "[r]econnect, [s]hell, [q]uit: "
    read -n 1 -r _response
    echo ""

    case "${_response}" in
        s|S) bash ;;
        q|Q) exit 0 ;;
        *) echo "Reconnecting..." ;;
    esac
done
