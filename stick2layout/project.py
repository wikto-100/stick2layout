# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Version 1 project files, names, grid coordinates and schematic lookup."""

import json
import re
from pathlib import Path

LAYERS = ("ndiff", "pdiff", "poly", "metal1", "metal2")
CUTS = ("contact", "via1")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_!.$:\[\]<>-]*\Z")
CELL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,30}\Z")
METALS = ("metal1", "metal2")


class DesignError(ValueError):
    """An input or design problem that can be shown directly to the user.

    The CLI prints code. The editor uses entities to highlight the offending drawing IDs.
    """

    def __init__(self, message, code="input", entities=()):
        super().__init__(message)
        self.code = code
        self.entities = tuple(entities)

    def json(self):
        return {"code": self.code, "message": str(self), "entities": self.entities}


def blank(name="untitled"):
    """Create a fresh version 1 diagram. Empty diagrams can be saved before they can be solved."""
    return {
        "version": 1,
        "name": name,
        "supplies": {"power": "VDD", "ground": "GND"},
        "sticks": [],
        "cuts": [],
        "pins": [],
    }


def valid_name(value, role):
    """Validate a net or object identifier, allowing SPICE node 0 for ground and pins."""
    ground_zero = role in ("ground", "pin", "schematic pin") and value == "0"
    if not isinstance(value, str) or (not ground_zero and not NAME.fullmatch(value)) or len(value) > 80:
        raise DesignError(f"Invalid {role} name {value!r}.")
    return value


def point(value):
    """Return a bounded integer pair in drawing coordinates. Distance here has no physical scale."""
    if (
        not isinstance(value, (tuple, list))
        or len(value) != 2
        or any(type(v) is not int or abs(v) > 200 for v in value)
    ):
        raise DesignError("Stick coordinates must be integer grid points from −200 to 200.")
    return tuple(value)


def validate_project(data):
    """Validate the file structure and return the original dictionary.

    IDs are unique across sticks, cuts and pins. Electrical checks belong in design.extract_sticks
    so an unfinished edit can still be saved.
    """
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise DesignError("Open a stick2layout version 1 JSON project.")
    if not isinstance(data.get("name"), str) or not CELL_NAME.fullmatch(data["name"]):
        raise DesignError(
            "Use a cell name of 1–31 letters, digits or underscores, starting with a letter or underscore."
        )
    supplies = data.get("supplies")
    if not isinstance(supplies, dict):
        raise DesignError("Set the power and ground names in the project.")
    power, ground = (valid_name(supplies.get(key), key) for key in ("power", "ground"))
    if power.casefold() == ground.casefold():
        raise DesignError("Power and ground must have different names.")
    embedded = data.get("schematic")
    if embedded is not None:
        if not isinstance(embedded, dict) or not isinstance(embedded.get("text"), str):
            raise DesignError(
                'The saved schematic must be an object with the netlist in "text".', "schematic"
            )
        if len(embedded["text"]) > 2_000_000:
            raise DesignError("The saved schematic is larger than 2 MB.", "schematic")
        if any(
            not isinstance(embedded.get(k, ""), str) or len(embedded.get(k, "")) > 250
            for k in ("top", "name")
        ):
            raise DesignError(
                'The saved schematic\'s "top" and "name" must be text of up to 250 characters.', "schematic"
            )
    ids = set()
    for key in ("sticks", "cuts", "pins"):
        items = data.get(key)
        if not isinstance(items, list) or len(items) > 250:
            raise DesignError(f"Expected a list of up to 250 {key}.")
        for item in items:
            if not isinstance(item, dict):
                raise DesignError(f"Each entry in {key} must be an object.")
            ident = valid_name(item.get("id"), "object")
            if ident in ids:
                raise DesignError(f"Object ID {ident} appears twice.")
            ids.add(ident)
            if key == "sticks":
                if item.get("layer") not in LAYERS:
                    raise DesignError("Use a supported stick layer.", "layer", (ident,))
                a, b = point(item.get("a")), point(item.get("b"))
                if a == b or (a[0] != b[0] and a[1] != b[1]):
                    raise DesignError("Draw a nonzero horizontal or vertical stick.", "direction", (ident,))
            elif key == "cuts":
                point(item.get("at"))
                if item.get("kind") not in CUTS:
                    raise DesignError("Choose Contact or Via1.", "layer", (ident,))
            else:
                point(item.get("at"))
                valid_name(item.get("name"), "pin")
                if item.get("layer") not in METALS:
                    raise DesignError("Place pins on Metal1 or Metal2.", "layer", (ident,))
    return data


def sibling_schematic(path):
    """The CDL/SPICE file saved next to a project: CELL.stick.json -> CELL.cdl (or .sp/.spi/.cir/.spice)."""
    path = Path(path)
    stem = path.name.removesuffix(".stick.json") if path.name.endswith(".stick.json") else path.stem
    for ext in (".cdl", ".sp", ".spi", ".cir", ".spice"):
        candidate = path.with_name(stem + ext)
        if candidate.is_file():
            return candidate
    return None


def project_schematic(path, data):
    """The schematic of a loaded project: the copy saved inside it, else CELL.cdl next to it.
    Returns (text, file name, subcircuit or None); the text is empty when there is neither."""
    stored = data.get("schematic") or {}
    if stored.get("text"):
        return stored["text"], stored.get("name", ""), stored.get("top") or None
    sibling = sibling_schematic(path)
    if sibling is not None:
        return sibling.read_text(encoding="utf-8"), sibling.name, None
    return "", "", None


def load_project(path):
    """Read a UTF-8 project. The caller chooses its netlist separately with project_schematic."""
    try:
        return validate_project(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DesignError(f"Cannot open the stick file: {exc}") from exc


def export_paths(folder, cell):
    """Default CLI filenames keyed by Build.export argument."""
    return {
        "skill": folder / f"{cell}.il",
        "gds": folder / f"{cell}.gds",
        "report": folder / f"{cell}.report.json",
        "drc": folder / f"{cell}.lyrdb",
        "spice": folder / f"{cell}.extracted.spice",
    }


def validate_outputs(outputs, inputs=()):
    """Check all destinations before replacing any files, including path aliases."""
    protected = {Path(path).resolve() for path in inputs if path is not None}
    seen = set()
    for path in outputs:
        if path is None:
            continue
        target = Path(path).resolve()
        if target in protected or target in seen:
            raise DesignError(f"Choose a distinct output path for {path}.")
        if target.exists() and not target.is_file():
            raise DesignError(f"Expected a file at {path}.")
        if any(parent.exists() and not parent.is_dir() for parent in target.parents):
            raise DesignError(f"Invalid output directory for {path}.")
        seen.add(target)
    if seen.intersection(parent for path in seen for parent in path.parents):
        raise DesignError("An output file cannot also be an output directory.")
