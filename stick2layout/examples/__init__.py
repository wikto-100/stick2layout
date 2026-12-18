# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Bundled MOS-only examples, including transport with a stacked Via1."""
from importlib.resources import files
import json

NAMES = ("INV", "NAND2", "NOR2")


def example(name):
    """(project, netlist text) of a bundled example."""
    base = files(__package__)
    return (json.loads(base.joinpath(f"{name}.stick.json").read_text(encoding="utf-8")),
            base.joinpath(f"{name}.cdl").read_text(encoding="utf-8"))
