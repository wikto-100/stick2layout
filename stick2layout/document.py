# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Editable drawing, undo history and version 1 file persistence."""

import json
import re
from collections import deque
from copy import deepcopy
from pathlib import Path

from .geometry import write_atomic
from .project import CELL_NAME, blank, validate_project


def file_cell(path):
    """Turn a file stem into a valid fallback cell name, stripping both suffixes of .stick.json."""
    stem = Path(path).stem.removesuffix(".stick")
    name = re.sub("[^A-Za-z0-9_]", "_", stem)
    return ("_" + name if name[:1].isdigit() else name)[:31] or "untitled"


def supply_names(pins):
    """Use a port's exact spelling when only one common alias matches each supply."""
    names = blank()["supplies"]
    for role, aliases in (("power", {"vdd", "vcc", "vpwr", "vdda"}),
                          ("ground", {"gnd", "vss", "vgnd", "vssa", "0"})):
        matches = [p for p in pins if p.casefold().rstrip("!") in aliases]
        if len(matches) == 1:
            names[role] = matches[0]
    return names


class Document:
    """Hold the active project, unsaved state, paths and bounded drawing history.

    The netlist panel owns live text. The schematic in the project dictionary is the last saved
    copy, so checks and generation receive the current text separately.
    """

    def __init__(self, project, filename=None):
        self.project = project
        self.filename = filename
        self.netlist_dir = None
        self.dirty = False
        self.history = deque(maxlen=120)
        self.redo_history = deque(maxlen=120)
        self.auto_name = not filename and project["name"] == "untitled"
        self.defaults = blank()["supplies"]
        self.overrides = {} if self.auto_name else project["supplies"].copy()

    def follow_netlist(self, circuit, source_name):
        """Update a new diagram's name and inferred supplies, keeping saved or explicit choices."""
        if self.auto_name:
            self.project["name"] = (circuit.name if circuit and CELL_NAME.fullmatch(circuit.name)
                                    else file_cell(source_name) if source_name else "untitled")
        self.defaults = supply_names(circuit.pins if circuit else ())
        self.project["supplies"] = self.defaults | self.overrides

    def set_supplies(self, names):
        """Record edits as overrides. Clear a field to use its current inferred value again."""
        changes = {k: v for k, v in names.items() if v != self.project["supplies"][k]}
        if not changes:
            return False
        self.stash()
        for key, value in changes.items():
            if value:
                self.overrides[key] = value
            else:
                self.overrides.pop(key, None)
        self.project["supplies"] = self.defaults | self.overrides
        return True

    def snapshot(self):
        """Copy only editable geometry and manual supply names. Netlist text has its own history."""
        drawing = {key: deepcopy(self.project[key]) for key in ("sticks", "cuts", "pins")}
        return drawing, self.overrides.copy()

    def stash(self):
        """Record the state immediately before a drawing edit and discard the old redo branch."""
        self.history.append(self.snapshot())
        self.redo_history.clear()

    def undo(self, redo=False):
        """Move one snapshot between stacks and reapply overrides to the current supply defaults."""
        source, target = self.history, self.redo_history
        if redo:
            source, target = target, source
        if not source:
            return False
        target.append(self.snapshot())
        drawing, self.overrides = source.pop()
        self.project.update(drawing, supplies=self.defaults | self.overrides)
        return True

    def save(self, path, text, top, source_name):
        """Validate and write a version 1 file before committing the new path and clean state."""
        payload = self.project.copy()
        if self.auto_name and payload["name"] == "untitled":
            payload["name"] = file_cell(path)
        if text.strip():
            payload["schematic"] = {"text": text, "top": top or "", "name": source_name[:250]}
        else:
            payload.pop("schematic", None)
        validate_project(payload)
        write_atomic(path, json.dumps(payload, indent=2) + "\n")
        self.project = payload
        self.filename = path
        self.auto_name = False
        self.dirty = False
