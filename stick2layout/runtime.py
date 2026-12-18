# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Dependency check with an actionable message (run.sh installs everything into .venv)."""
import importlib.util


def available(module):
    return importlib.util.find_spec(module) is not None


def prepare():
    """Check the layout dependencies before starting the editor, build or verification.

    The check command only reads and compares circuits, so it can skip this step.
    """
    missing = [m for m in ("ortools", "klayout") if not available(m)]
    if missing:
        raise ModuleNotFoundError(f"Missing Python package(s): {', '.join(missing)}")
