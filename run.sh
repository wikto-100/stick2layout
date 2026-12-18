#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

# Start stick2layout. With no arguments it opens the editor; otherwise it runs the CLI
# (check / build / verify, see --help). On first use it creates .venv next to this script
# and installs the dependencies (OR-Tools, KLayout, PyQt6) into it. Works through a symlink.
set -euo pipefail
app_dir="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)"
venv="$app_dir/.venv"
stamp="$venv/.installed"

if [[ ! -x "$venv/bin/python" || ! -e "$stamp" || "$app_dir/pyproject.toml" -nt "$stamp" ]]; then
    echo "stick2layout: setting up $venv (first run only)..." >&2
    if command -v uv >/dev/null 2>&1; then
        [[ -x "$venv/bin/python" ]] || uv venv -q "$venv"
        uv pip install -q --python "$venv/bin/python" -e "$app_dir[gui]"
    else
        [[ -x "$venv/bin/python" ]] || python3 -m venv "$venv"
        "$venv/bin/python" -m pip install -q -e "$app_dir[gui]"
    fi
    touch "$stamp"
fi

export PYTHONPATH="$app_dir${PYTHONPATH:+:$PYTHONPATH}"
exec "$venv/bin/python" -m stick2layout "$@"
