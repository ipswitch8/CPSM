#!/bin/bash
# -*- coding: utf-8 -*-
# CPSM ssh-shell launcher template.
# Placeholders rendered by TemplateService.render() before execution.
# All placeholder values are shlex.quote'd by the renderer (safe_render=True).
#
# Placeholders:
#   ssh_options     — (optional) extra SSH flags from settings.default_ssh_options
#   identity_file   — (optional) path to identity file
#   user            — SSH login username
#   host            — remote hostname or IP
#   project_folder  — (optional) remote directory to cd into
set -o pipefail

_SSH_OPTIONS='-o ConnectTimeout=10 -o ServerAliveInterval=30'
_IDENTITY_FILE=/home/ops/.ssh/id_ed25519
_USER=ops
_HOST=bastion.example.com
_PROJECT_FOLDER=/var/www

# Build identity file argument (only when non-empty).
#
# The -o IdentitiesOnly=yes is not decoration. ssh treats -i as an ADDITION to
# the identities it already means to offer -- every key in ssh-agent, plus the
# default ~/.ssh/id_* files -- so without it the key this connection was
# configured with need not be the key that authenticates, and an agent holding
# more keys than the server's MaxAuthTries (commonly 6) can have the
# connection dropped before the right one is tried. The pin still lets the
# agent SIGN; it only stops it volunteering keys nobody asked for.
#
# Whether to add it is decided in Python, by TemplateService, and arrives here
# as the pin_identity placeholder -- non-empty means pin. (Not written with
# braces here: the renderer substitutes tokens inside comments too, and a
# braced token with no default raises when the value is empty.)
#
# This script does NO ssh-option parsing, deliberately. It was tried twice in
# shell and was wrong both times:
# once suppressing the pin for an unrelated option merely CONTAINING the text
# (ProxyCommand=/usr/bin/identitiesonlyproxy.sh) and once missing the
# concatenated -oIdentitiesOnly=no form, which ssh accepts. See
# _ssh_option_values() and _build_context() in
# cpsm/services/template_service.py.
#
# The reason a decision is needed at all: OpenSSH uses the FIRST value it
# obtains for a parameter, and ${_ID_ARG} is expanded BEFORE ${_SSH_OPTIONS} on
# every command line below, so pinning unconditionally would silently override
# a user who deliberately set IdentitiesOnly=no.
_PIN_IDENTITY=1
#
# An array, so that an identity path with spaces stays one argument.  Every
# command line also ends the options with "--" before the destination, so that
# a user or host starting with "-" cannot be read as an option.
_ID_ARG=()
if [ -n "${_IDENTITY_FILE}" ]; then
    _ID_ARG=(-i "${_IDENTITY_FILE}")
    if [ -n "${_PIN_IDENTITY}" ]; then
        _ID_ARG=(-o IdentitiesOnly=yes "${_ID_ARG[@]}")
    fi
fi

# Print $1 as one single-quoted POSIX shell word, readable by any sh.
_sq() {
    local _quote="'\\''"
    printf "'%s'" "${1//\'/${_quote}}"
}

# ssh joins its command words into one string that the remote login shell
# parses again.  So the command is sent as ONE string in which each part is
# quoted for that shell: the script for "bash -c", and the project folder,
# which reaches the script as $1 and is never parsed as code.
#
# The folder arrives as written, so the script expands a leading "~" itself.
if [ -n "${_PROJECT_FOLDER}" ]; then
    # Not $(cat << ...): bash 3.2 (macOS) misparses "case" inside that.
    # read returns non-zero at the end of the input.
    IFS= read -r -d '' _ENTER << 'REMOTE_ENTER_EOF' || true
_dir=$1
case "${_dir}" in
    "~" | "~/"*) _dir="${HOME}${_dir#"~"}" ;;
    "~"*)
        _name=${_dir%%/*}
        _home=$(getent passwd "${_name#"~"}" | cut -d: -f6)
        [ -n "${_home}" ] && _dir="${_home}${_dir#"${_name}"}"
        ;;
esac
# "cd -" means the previous directory, even after "--".
case "${_dir}" in -*) _dir="./${_dir}" ;; esac
cd -- "${_dir}" || {
    echo "ERROR: Cannot cd to $1"
    exit 1
}
exec bash -il
REMOTE_ENTER_EOF
    # shellcheck disable=SC2086
    exec ssh -tt "${_ID_ARG[@]}" ${_SSH_OPTIONS} -- "${_USER}@${_HOST}" \
        "bash -ilc $(_sq "${_ENTER}") bash $(_sq "${_PROJECT_FOLDER}")"
else
    # shellcheck disable=SC2086
    exec ssh -tt "${_ID_ARG[@]}" ${_SSH_OPTIONS} -- "${_USER}@${_HOST}" exec bash -il
fi
