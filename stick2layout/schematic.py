# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Flat CDL/SPICE input and circuit records. Device dimensions use nanometres."""

from dataclasses import dataclass, field
from decimal import Decimal
import re

from .project import DesignError, valid_name

DEVICE_MODELS = {
    "nmos": "nmos",
    "pmos": "pmos",
    "nmos_vtg": "nmos",
    "pmos_vtg": "pmos",
}


@dataclass(frozen=True)
class Device:
    """One four-terminal MOS. A drawing has no W or L until matched to a schematic.

    The constructor takes gate, source, drain and bulk. A SPICE device line puts drain first.
    """

    name: str
    kind: str
    g: str
    s: str
    d: str
    b: str
    w: Decimal | None = None  # nm
    l: Decimal | None = None  # nm
    fingers: int = 1  # drawn fingers sharing this schematic device (w is per finger)

    def connections(self, swap=False):
        """Keep gate and bulk fixed while trying either source/drain orientation."""
        return (self.g, self.b, self.d, self.s) if swap else (self.g, self.b, self.s, self.d)

    def json(self):
        return {
            "id": self.name,
            "kind": self.kind,
            "gate": self.g,
            "source": self.s,
            "drain": self.d,
            "bulk": self.b,
            "w_nm": float(self.w) if self.w is not None else None,
            "l_nm": float(self.l) if self.l is not None else None,
            "fingers": self.fingers,
        }


@dataclass
class Circuit:
    """Common representation for the drawing, the selected netlist cell and extracted GDS."""

    name: str
    pins: tuple[str, ...]
    devices: list[Device]
    directions: dict = field(default_factory=dict)  # pin -> input/output/inputOutput, from *.PININFO

    def json(self):
        return {"name": self.name, "pins": self.pins, "devices": [d.json() for d in self.devices]}


PININFO = {"i": "input", "o": "output", "b": "inputOutput"}


def pin_directions(circuit, supplies=()):
    """Virtuoso terminal directions: *.PININFO when the netlist has it, else inferred.

    Supplies are inputOutput, nets that only drive gates are inputs, the rest outputs.
    """
    supplies = {name.casefold() for name in supplies}
    result = {}
    for pin in circuit.pins:
        given = circuit.directions.get(pin)
        if given:
            result[pin] = given
        elif pin.casefold() in supplies:
            result[pin] = "inputOutput"
        elif all(pin not in (d.s, d.d, d.b) for d in circuit.devices):
            result[pin] = "input"
        else:
            result[pin] = "output"
    return result


NUMBER = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(meg|[fpnumkg])?\Z", re.I)


def dimension(value):
    """Convert a SPICE length to decimal nanometres. A bare number is in metres."""
    match = NUMBER.fullmatch(value)
    if not match:
        raise DesignError(f"Use a numeric W or L in the schematic, such as 145n. Got {value!r}.", "size")
    n, suffix = match.groups()
    exponent = {None: 9, "f": -6, "p": -3, "n": 0, "u": 3, "m": 6, "k": 12, "meg": 15, "g": 18}
    try:
        result = Decimal(n).scaleb(exponent[suffix.lower() if suffix else None])
    except ArithmeticError as exc:
        raise DesignError(f"Dimension out of range: {value!r}.", "size") from exc
    if not Decimal(0) < result <= Decimal(2000):
        raise DesignError("W and L must be positive and no larger than 2000 nm.", "size")
    return result.normalize()


def _logical_lines(text):
    """Join continuations and keep the first line number for diagnostics. Preserve *.PININFO."""
    lines = []
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line[:9].casefold() == "*.pininfo":
            lines.append((no, line))  # Virtuoso CDL pin directions, e.g. A:I VOUT:O VDD:B
            continue
        if not line or line.startswith("*"):
            continue
        line = re.split(r"\s(?:\$|;|//)", line, maxsplit=1)[0].strip()
        if line.startswith("+"):
            if not lines:
                raise DesignError(f"Unmatched CDL continuation at line {no}.", "schematic")
            first_no, previous = lines[-1]
            lines[-1] = (first_no, previous + " " + line[1:].strip())
        else:
            if line:
                lines.append((no, line))
    return lines


def subcircuits(text):
    """Index the declarations once. Only the selected body needs to be MOS-only."""
    cells = {}
    opened = None
    for no, line in _logical_lines(text):
        tokens = line.split()
        command = tokens[0].casefold()
        if command == ".subckt":
            if opened is not None or len(tokens) < 3:
                raise DesignError(f"Invalid .subckt declaration at line {no}.", "schematic")
            key = tokens[1].casefold()
            if key in cells:
                raise DesignError(f"Duplicate subcircuit {tokens[1]}.", "schematic")
            pins = []
            for token in tokens[2:]:
                if "=" in token or token.casefold() == "params:":
                    break
                pins.append(valid_name(token, "schematic pin"))
            if not pins or len({p.casefold() for p in pins}) != len(pins):
                raise DesignError(f"Missing or duplicate schematic ports at line {no}.", "schematic")
            cells[key] = (tokens[1], tuple(pins), [], {})
            opened = key
        elif command == "*.pininfo":
            if opened is not None:
                for token in tokens[1:]:
                    pin, _, kind = token.rpartition(":")
                    if pin and kind.casefold() in PININFO:
                        cells[opened][3][pin.casefold()] = PININFO[kind.casefold()]
        elif command == ".ends":
            if opened is None or (len(tokens) > 1 and tokens[1].casefold() != opened):
                raise DesignError(f"Unmatched .ends at line {no}.", "schematic")
            opened = None
        elif opened is not None:
            cells[opened][2].append((no, line))
    if opened is not None:
        raise DesignError(f"Missing .ends for {cells[opened][0]}.", "schematic")
    if not cells:
        raise DesignError(
            "Export a flat CDL/SPICE .SUBCKT with its ports and four-terminal MOS devices.", "schematic"
        )
    return cells


def parse_schematic(text, top=None):
    """Read only the selected cell. Includes and model directives are never executed."""
    return parse_cell(subcircuits(text), top)


def parse_cell(cells, top=None):
    """Parse the selected body from subcircuits(). Require a choice when several cells exist.

    Nets are case insensitive. Use the spelling from the port list for labels and fold internal
    names so repeated references share one node.
    """
    if top and top.casefold() not in cells:
        raise DesignError(
            f"Subcircuit {top} not found. Available: {', '.join(c[0] for c in cells.values())}.", "schematic"
        )
    if not top and len(cells) != 1:
        raise DesignError(
            f"Select the top subcircuit: {', '.join(c[0] for c in cells.values())}.", "schematic"
        )
    name, pins, body, info = cells[top.casefold()] if top else next(iter(cells.values()))
    port_names = {pin.casefold(): pin for pin in pins}

    def net(raw):
        normalized = raw.casefold()
        return port_names.get(normalized, normalized)

    devices, ids = [], set()
    for no, line in body:
        tokens = line.replace("(", " ").replace(")", " ").split()
        if not tokens:
            raise DesignError(f"Empty device statement at line {no}.", "device")
        instance = tokens[0]
        if instance.casefold() in (".param", ".global", ".model", ".include", ".lib"):
            continue  # Numeric dimensions are read below. No directive is executed.
        if not instance.casefold().startswith("m") or len(tokens) < 6:
            raise DesignError(
                f"Line {no} ({instance}): use only flat, four-terminal PMOS and NMOS devices.", "device"
            )
        d, g, s, b, model = tokens[1:6]
        kind = DEVICE_MODELS.get(model.casefold())
        if kind is None:
            raise DesignError(
                f"Line {no}: model {model} is unsupported. Use nmos, pmos, nmos_vtg or pmos_vtg.", "model"
            )
        values = {}
        for key, value in re.findall(r"(\w+)\s*=\s*(\S+)", " ".join(tokens[6:])):
            key = key.casefold()
            if key in ("w", "l", "m", "nf") and key in values:
                raise DesignError(f"{instance}: duplicate parameter {key}.", "device")
            values[key] = value
        for multiplicity in ("m", "nf"):
            if multiplicity in values:
                try:
                    valid = Decimal(values[multiplicity]) == 1
                except ArithmeticError:
                    valid = False
                if not valid:
                    raise DesignError(
                        f"{instance}: set m=1 and nf=1 in the schematic and draw the fingers as separate poly columns.",
                        "device",
                    )
        if "w" not in values or "l" not in values:
            raise DesignError(f"{instance}: supply numeric W and L on every device.", "size")
        if instance.casefold() in ids:
            raise DesignError(f"Duplicate instance {instance}.", "schematic")
        ids.add(instance.casefold())
        devices.append(
            Device(
                instance, kind, net(g), net(s), net(d), net(b), dimension(values["w"]), dimension(values["l"])
            )
        )
    if not devices or len(devices) > 12:
        raise DesignError("Use a flat cell with 1–12 MOS devices.", "device")
    directions = {pin: info[pin.casefold()] for pin in pins if pin.casefold() in info}
    return Circuit(name, pins, devices, directions)
