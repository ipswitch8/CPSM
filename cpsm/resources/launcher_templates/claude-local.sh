#!/bin/bash
# -*- coding: utf-8 -*-
# CPSM claude-local launcher template.
# Placeholders rendered by TemplateService.render() before execution.
# All placeholder values are shlex.quote'd by the renderer (safe_render=True).
#
# Placeholders:
#   project_folder  — local directory to cd into; with sudo_user, a directory
#                     of that user (a relative one is under their home)
#   claude_options  — (optional) options to pass to claude
#   sudo_user       — (optional) if non-empty, run claude as this user via sudo
#   connection_id   — connection slug, part of the target user's scope name
#   session_memory_max, session_swap_max
#                   — (optional) caps in bytes; empty when CPSM runs sessions
#                     without scopes
set -o pipefail

_PROJECT_FOLDER={{project_folder}}
_CLAUDE_OPTIONS={{claude_options|}}
_SUDO_USER={{sudo_user|}}
_CONN_ID={{connection_id|}}
_SESSION_MEMORY_MAX={{session_memory_max|}}
_SESSION_SWAP_MAX={{session_swap_max|}}
_ATTEMPT=0
# Set by a run in the target user's scope, which judges OOM kills there: yes|no.
_OOM_VERDICT=""

# Tell CPSM where this pane's session is charged.  The launcher's pid marks the
# note as this run's, not one left on the pane by an earlier launch.
_publish() {
    [ -n "${TMUX_PANE:-}" ] || return 0
    tmux set-option -p -t "${TMUX_PANE}" @cpsm_run_as "$$:$1" >/dev/null 2>&1 || true
}

# True when the target user's own service manager can hold the session: sets
# _uid and _shell, else _why.  Nothing here uses sudo or changes anything.
_target_manager() {
    _uid=$(id -u -- "${_SUDO_USER}" 2>/dev/null) || {
        _why="no such user"
        return 1
    }
    [ "$(loginctl show-user "${_SUDO_USER}" --property=Linger --value 2>/dev/null)" = "yes" ] || {
        _why="linger is not enabled for ${_SUDO_USER}"
        return 1
    }
    systemctl is-active --quiet "user@${_uid}.service" 2>/dev/null || {
        _why="the service manager of ${_SUDO_USER} is not running"
        return 1
    }
    # "sudo -i" runs "<login shell> -c ...", so a sudo rule for that covers
    # running the same program the same way.
    _shell=$(getent passwd "${_SUDO_USER}" | cut -d: -f7)
    case "${_shell##*/}" in
        bash | sh | dash | zsh | ksh) ;;
        *)
            _why="the login shell of ${_SUDO_USER} is not a POSIX shell"
            return 1
            ;;
    esac
}

# Sets _dir to folder $1 with a leading "~" or "~name" expanded, "~" being the
# home $2.  The folder arrives as written (quoted), so no shell has done this.
_expand_tilde() {
    local name home
    _dir=$1
    # shellcheck disable=SC2088  # a literal "~" is what is matched
    case "${_dir}" in
        "~" | "~/"*) _dir="$2${_dir#"~"}" ;;
        "~"*)
            name=${_dir%%/*}
            home=$(getent passwd "${name#"~"}" 2>/dev/null | cut -d: -f6)
            [ -z "${home}" ] || _dir="${home}${_dir#"${name}"}"
            ;;
    esac
}

# Runs as the target user, inside the session scope.  $1 = project folder,
# $2 = claude options.  86: OOM-killed.  87: SIGKILL, but not an OOM kill.
_judged_claude() {
    local before status _dir
    _expand_tilde "$1" "${HOME}"
    case "${_dir}" in /*) ;; *) _dir="${HOME}/${_dir}" ;; esac
    cd -- "${_dir}" || {
        echo "ERROR: Cannot cd to ${_dir}"
        exit 1
    }
    before=$(_oom_kills)
    claude $2
    status=$?
    _was_oom_kill "${status}" "${before}" && exit 86
    case "${status}" in
        137) exit 87 ;;
        86 | 87) exit 1 ;;
    esac
    exit "${status}"
}

# Runs as the target user.  $1 = uid, $2 = unit name, $3 = memory cap, $4 = swap
# cap, $5 = description, $6 = project folder, $7 = claude options.  Exits 85
# when the manager cannot start a scope, so that claude has not been started.
_in_target_scope() {
    export XDG_RUNTIME_DIR="/run/user/$1"
    unset DBUS_SESSION_BUS_ADDRESS
    # As "sudo -i" does: start in this user's home.
    cd "${HOME}" 2>/dev/null || true
    local scope=(systemd-run --user --scope --quiet --collect --slice=cpsm.slice
        -p "MemoryMax=$3" -p "MemorySwapMax=$4" -p OOMPolicy=continue)
    "${scope[@]}" --unit="cpsm-probe-$2" true >/dev/null 2>&1 || exit 85
    "${scope[@]}" --unit="$2" --description="$5" -- bash -ic "$(
        declare -p _PROC_CGROUP _CGROUP_ROOT
        declare -f _oom_kills _was_oom_kill _expand_tilde _judged_claude
    )
_judged_claude \"\$@\"" cpsm "$6" "$7"
    local status=$?
    [ "${status}" -eq 85 ] && status=1
    exit "${status}"
}

# "sudo -i" gives the target a new environment whatever sudoers says; "sudo"
# without it passes the caller's on under "Defaults !env_reset".  So sudo itself
# is started with only what "sudo -i" would take from this one: DISPLAY, PATH,
# TERM and the usual env_keep and env_check names.
_login_environment() {
    local name
    _login_env=("SHELL=${_shell}")
    for name in PATH TERM DISPLAY XAUTHORITY XAUTHORIZATION KRB5CCNAME HOSTNAME \
        COLORS COLORTERM LS_COLORS XDG_CURRENT_DESKTOP LANG LANGUAGE \
        LINGUAS TZ $(compgen -e LC_); do
        [ -z "${!name+set}" ] || _login_env+=("${name}=${!name}")
    done
}

# Run claude under the target user's own manager.  One sudo call, so it asks
# for a password no more often than the plain path.  Returns 85 when claude was
# not started and the plain path should be used.
_run_in_target_manager() {
    local unit script status
    _target_manager || return 85
    _ATTEMPT=$((_ATTEMPT + 1))
    unit="cpsm-session-${_CONN_ID}-$(date +%s)-$$-${_ATTEMPT}"
    script="$(
        declare -p _PROC_CGROUP _CGROUP_ROOT
        declare -f _oom_kills _was_oom_kill _expand_tilde _judged_claude _in_target_scope
    )
_in_target_scope \"\$@\""
    _publish "${_uid}:${unit}"
    # The values travel as arguments: no shell ever parses them as code.
    # The command starts with "-c", as under "sudo -i", for sudo rules that say
    # so; the login shell is started from inside it.
    _login_environment
    (cd / && env -i "${_login_env[@]}" sudo -u "${_SUDO_USER}" -H "${_shell}" -c \
        'exec "$0" -l -c '\''exec bash -c "$0" cpsm "$@"'\'' "$@"' "${_shell}" \
        "${script}" "${_uid}" "${unit}" "${_SESSION_MEMORY_MAX}" "${_SESSION_SWAP_MAX}" \
        "CPSM session ${_CONN_ID}" "${_PROJECT_FOLDER}" "${_CLAUDE_OPTIONS}")
    status=$?
    case "${status}" in
        85) _why="the service manager of ${_SUDO_USER} did not accept a scope" ;;
        86 | 137)
            # 137: the shell in the scope was killed too, so no counter is left.
            _OOM_VERDICT=yes
            status=137
            ;;
        87)
            _OOM_VERDICT=no
            status=137
            ;;
        *) _OOM_VERDICT=no ;;
    esac
    return "${status}"
}

_connect() {
    # Run claude as a child process (NOT exec) so control returns to the [r/s/q] loop on exit.
    if [ -z "${_SUDO_USER}" ]; then
        local _dir
        _expand_tilde "${_PROJECT_FOLDER}" "${HOME}"
        # "cd -" means the previous directory, even after "--".
        case "${_dir}" in -*) _dir="./${_dir}" ;; esac
        cd -- "${_dir}" || {
            echo "ERROR: Cannot cd to ${_PROJECT_FOLDER}"
            return 1
        }
        claude ${_CLAUDE_OPTIONS}
        return
    fi

    # With sudo_user the folder is that user's, and the launching user may not
    # be able to enter it: only the target changes directory, on both paths.

    if [ -n "${_SESSION_MEMORY_MAX}" ]; then
        _run_in_target_manager
        local status=$?
        [ "${status}" -eq 85 ] || return "${status}"
        _publish launching
        echo "Note: this session is charged to the launching user: ${_why}."
    fi

    # "sudo -i" joins its arguments into one string for the target's login shell,
    # putting a backslash before every character except letters, digits, "_",
    # "-" and "$" (sudo(8)).  So a plain "$1" is expanded, empty, by that login
    # shell.  The script below therefore uses only "${..}" and "$(..)", which
    # arrive unexpanded, has no newline (an escaped one is dropped), and gets
    # its values as base64, which holds nothing that shell could expand.
    sudo -u "${_SUDO_USER}" -i bash -ic \
        'd="$(printf %s "${1}" | base64 -d)"; case "${d}" in "~" | "~/"*) d="${HOME}${d#?}" ;; "~"*) n="${d%%/*}"; h="$(getent passwd "${n#?}" | cut -d: -f6)"; d="${h:-${HOME}/${n}}${d#"${n}"}" ;; /*) ;; *) d="${HOME}/${d}" ;; esac; cd -- "${d}" || { echo "ERROR: Cannot cd to ${d}"; exit 1; }; claude $(printf %s "${2}" | base64 -d)' -- \
        "$(printf %s "${_PROJECT_FOLDER}" | base64 | tr -d '\n')" \
        "$(printf %s "${_CLAUDE_OPTIONS}" | base64 | tr -d '\n')"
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
    _OOM_VERDICT=""
    _connect
    _result=$?

    echo ""
    if [ "${_OOM_VERDICT}" = "yes" ] \
        || { [ -z "${_OOM_VERDICT}" ] && _was_oom_kill "${_result}" "${_oom_before}"; }; then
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
        s|S)
            (
                # With sudo_user this is still the launching user's shell: start
                # it in the project folder if that user can get there.
                if [ -n "${_SUDO_USER}" ]; then
                    _home=$(getent passwd "${_SUDO_USER}" 2>/dev/null | cut -d: -f6)
                    _expand_tilde "${_PROJECT_FOLDER}" "${_home:-/nonexistent}"
                    case "${_dir}" in
                        /*) ;;
                        *) _dir="${_home:-/nonexistent}/${_dir}" ;;
                    esac
                    cd -- "${_dir}" 2>/dev/null \
                        || echo "Note: cannot cd to ${_dir}; the shell starts in ${PWD}."
                fi
                bash
            )
            ;;
        q|Q) exit 0 ;;
        *) echo "Reconnecting..." ;;
    esac
done
