#!/bin/bash
# -*- coding: utf-8 -*-
# CPSM local-shell launcher template.
# Placeholders rendered by TemplateService.render() before execution.
# All placeholder values are shlex.quote'd by the renderer (safe_render=True).
#
# Placeholders:
#   project_folder  — local directory to cd into
set -o pipefail

_PROJECT_FOLDER=/home/user/workspace

# The folder arrives as written (quoted), so a leading "~" is expanded here.
_dir=${_PROJECT_FOLDER}
# shellcheck disable=SC2088  # a literal "~" is what is matched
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
    echo "ERROR: Cannot cd to ${_PROJECT_FOLDER}"
    exit 1
}
exec "${SHELL:-/bin/bash}" -il
