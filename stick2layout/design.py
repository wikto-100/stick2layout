# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Stick connectivity and size checks. Re-export the original design API."""

from bisect import bisect_left
from dataclasses import dataclass, field, replace

from .project import (
    CELL_NAME,
    CUTS,
    LAYERS,
    NAME,
    METALS,
    DesignError,
    blank,
    load_project,
    point,
    project_schematic,
    sibling_schematic,
    valid_name,
    validate_project,
)
from .schematic import (
    Circuit,
    Device,
    DEVICE_MODELS,
    PININFO,
    NUMBER,
    dimension,
    parse_schematic,
    pin_directions,
)
from .matching import compare, reduce_fingers

__all__ = [
    "CELL_NAME",
    "CUTS",
    "LAYERS",
    "NAME",
    "METALS",
    "DesignError",
    "blank",
    "load_project",
    "point",
    "project_schematic",
    "sibling_schematic",
    "valid_name",
    "validate_project",
    "Circuit",
    "Device",
    "DEVICE_MODELS",
    "PININFO",
    "NUMBER",
    "dimension",
    "parse_schematic",
    "pin_directions",
    "compare",
    "reduce_fingers",
    "MAX_GATES",
    "Union",
    "points",
    "Landing",
    "Strap",
    "Drawing",
    "merge_gates",
    "extract_sticks",
    "check",
    "check_sizes",
]

MAX_GATES = 16  # poly columns, counting each folded finger


class Union:
    """Group connected grid points and diffusion sections before assigning net names."""

    def __init__(self):
        self.parents = {}

    def root(self, a):
        if a not in self.parents:
            self.parents[a] = a
        if self.parents[a] != a:
            self.parents[a] = self.root(self.parents[a])
        return self.parents[a]

    def join(self, a, b):
        ra, rb = self.root(a), self.root(b)
        if ra != rb:
            self.parents[rb] = ra


def points(stick):
    """Enumerate every grid point, including both ends, so mid-stick crossings are visible."""
    a, b = tuple(stick["a"]), tuple(stick["b"])
    if a[0] == b[0]:
        return [(a[0], y) for y in range(min(a[1], b[1]), max(a[1], b[1]) + 1)]
    return [(x, a[1]) for x in range(min(a[0], b[0]), max(a[0], b[0]) + 1)]


@dataclass(frozen=True)
class Landing:
    """A Metal1 contact tied to a specific gate, strap or diffusion section.

    The solver can move the contact within that target. The original drawing coordinate is retained
    for identification.
    """

    ident: str
    target: str  # ndiff, pdiff, poly (a gate column) or strap
    slot: int  # diffusion section, gate index or strap index
    net: str
    at: tuple[int, int]
    part: int = 0  # in a section split by a diffusion break: 0 left piece, 1 right piece


@dataclass(frozen=True)
class Strap:
    """Horizontal poly joining gate columns: below the NMOS row, between the rows or above the
    PMOS row. Its gates are indices into Drawing.gates, left to right."""

    ident: str
    region: str  # below, between, above
    y: int  # drawn height, for the order of straps in one region
    gates: tuple[int, ...]


@dataclass
class Drawing:
    """Extracted topology shared by checking and placement.

    Gate i produces devices 2*i (NMOS) and 2*i+1 (PMOS). Sections i and i+1 lie on either side.
    check() fills dimensions using the device IDs after matching.
    """

    project: dict
    circuit: Circuit
    columns: list[int]
    gates: list[dict]
    landings: list[Landing]
    dimensions: dict | None = None
    net_layers: dict = field(default_factory=dict)  # net -> "metal2" if drawn with any Metal2, else "metal1"
    straps: list = field(default_factory=list)
    breaks: dict = field(default_factory=dict)  # ndiff/pdiff -> sections split by a diffusion break


def merge_gates(sticks):
    """Vertical poly sticks that touch or overlap in one column form one gate, so a gate may be
    drawn in pieces (for example extended to reach its contact). Each gate keeps the id of its
    lowest piece and lists all of them in "parts"."""
    merged = []
    for s in sorted(sticks, key=lambda s: (s["a"][0], min(s["a"][1], s["b"][1]))):
        x, (lo, hi) = s["a"][0], sorted((s["a"][1], s["b"][1]))
        last = merged[-1] if merged else None
        if last and last["a"][0] == x and lo <= last["b"][1]:
            last["b"][1] = max(last["b"][1], hi)
            last["parts"].append(s["id"])
        else:
            merged.append({"id": s["id"], "layer": "poly", "a": [x, lo], "b": [x, hi], "parts": [s["id"]]})
    return merged


def _trace_conductors(project):
    """Join touching points within each poly or metal layer.

    Leave diffusion as intervals until the gates are known. Joining a whole row now would short
    every source to its drain.
    """
    uf = Union()
    conductors = {layer: {} for layer in ("poly", *METALS)}
    pieces = {"ndiff": [], "pdiff": []}  # (left, right, y, id) per diffusion stick
    verticals, horizontals = [], []
    for stick in project["sticks"]:
        a, b, layer, sid = stick["a"], stick["b"], stick["layer"], stick["id"]
        pts = points(stick)
        if layer in ("ndiff", "pdiff"):
            if a[1] != b[1]:
                raise DesignError("Draw diffusion as horizontal sticks.", "diffusion", (sid,))
            pieces[layer].append((pts[0][0], pts[-1][0], pts[0][1], sid))
            continue
        if layer == "poly":
            (verticals if a[0] == b[0] else horizontals).append(stick)
        for xy in pts:
            key = (layer, *xy)
            conductors[layer][xy] = key
            uf.root(key)
        for left, right in zip(pts, pts[1:]):
            uf.join((layer, *left), (layer, *right))
    return uf, conductors, pieces, verticals, horizontals


def _diffusion_rows(pieces):
    """Merge touching intervals on each row, keeping the IDs needed for error highlights."""
    rows = {}  # layer -> (y, [(left, right, ids)] left to right; touching sticks form one piece)
    for layer, found in pieces.items():
        if not found:
            continue
        if len({y for *_, y, _ in found}) > 1:
            raise DesignError(
                "Keep all diffusion sticks of one type on one row (the same height).",
                "diffusion",
                tuple(i for *_, i in found),
            )
        merged = []
        for left, right, y, sid in sorted(found):
            if merged and left <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], right), merged[-1][2] + (sid,))
            else:
                merged.append((left, right, (sid,)))
        rows[layer] = (found[0][2], merged)
    if set(rows) != {"ndiff", "pdiff"} or rows["pdiff"][0] <= rows["ndiff"][0]:
        raise DesignError("Draw a PMOS diffusion row above the NMOS diffusion row.", "diffusion")
    return rows


def extract_sticks(project):
    """Turn connected grid points into nets, splitting diffusion at each gate."""
    validate_project(project)
    uf, conductors, pieces, verticals, horizontals = _trace_conductors(project)
    rows = _diffusion_rows(pieces)
    gates = merge_gates(verticals)
    if not 1 <= len(gates) <= MAX_GATES:
        raise DesignError(f"Draw 1–{MAX_GATES} vertical poly gates across both rows.", "gate")
    columns = [s["a"][0] for s in gates]
    for x in {x for x in columns if columns.count(x) > 1}:
        parts = tuple(i for g in gates if g["a"][0] == x for i in g["parts"])
        raise DesignError(
            "These poly sticks share a column without touching. Join them into one gate, "
            "or move one to its own column.",
            "gate",
            parts,
        )

    def piece_of(layer, x):
        """Index of the diffusion piece whose interior contains x, else None."""
        return next((k for k, (left, right, _) in enumerate(rows[layer][1]) if left < x < right), None)

    for gate, x in zip(gates, columns):
        ay, by = sorted((gate["a"][1], gate["b"][1]))
        if any(piece_of(layer, x) is None or not ay < y < by for layer, (y, _) in rows.items()):
            raise DesignError(
                "Each gate must cross the interior of both diffusion rows.", "gate", tuple(gate["parts"])
            )
    # A diffusion break: two pieces of one row between neighbouring gates. Each piece is its own node.
    breaks = {}
    for layer, (y, row) in rows.items():
        breaks[layer] = set()
        for k, (left, right, ids) in enumerate(row):
            inside = [x for x in columns if left < x < right]
            if not inside:
                raise DesignError("This diffusion piece has no gate on it.", "diffusion", ids)
            if k:
                section = bisect_left(columns, left)
                if section in breaks[layer]:
                    raise DesignError(
                        "Split a diffusion row at most once between two gates.", "diffusion", ids
                    )
                breaks[layer].add(section)

    # Poly straps: horizontal poly, outside the gate channels, joining the columns it touches.
    ny, py = rows["ndiff"][0], rows["pdiff"][0]
    straps = []
    for stick in sorted(horizontals, key=lambda s: s["a"][1]):
        y = stick["a"][1]
        left, right = sorted((stick["a"][0], stick["b"][0]))
        if y in (ny, py):
            raise DesignError(
                "Run poly straps above, below or between the diffusion rows, not along one.",
                "gate",
                (stick["id"],),
            )
        joined = tuple(
            i
            for i, (g, x) in enumerate(zip(gates, columns))
            if left <= x <= right and min(g["a"][1], g["b"][1]) <= y <= max(g["a"][1], g["b"][1])
        )
        if len(joined) < 2:
            raise DesignError(
                "A poly strap must join two or more gate columns: extend the gates to it.",
                "gate",
                (stick["id"],),
            )
        region = "below" if y < ny else "above" if y > py else "between"
        straps.append(Strap(stick["id"], region, y, joined))

    def diffusion(ix, iy):
        """(layer, section, part) of a contact point on diffusion, else None."""
        for layer, (y, row) in rows.items():
            if y != iy or ix in columns or not any(left <= ix <= right for left, right, _ in row):
                continue
            section = bisect_left(columns, ix)
            part = 0
            if section in breaks[layer]:
                part = int(
                    piece_of(layer, columns[section])
                    == next(k for k, (left, right, _) in enumerate(row) if left <= ix <= right)
                )
            return layer, section, part
        return None

    # Section i has i gates to its left. A break gives it separate left and right nodes.
    # A contact and a transistor must use exactly the same key to share that node.
    def node(layer, section, part):
        return ("diffusion", layer, section, part)

    endpoints = []
    occupied = set()
    for cut in project["cuts"]:
        xy = tuple(cut["at"])
        c1 = conductors["metal1"].get(xy)
        if c1 is None:
            raise DesignError("Place the cut on a Metal1 stick.", "contact", (cut["id"],))
        if cut["kind"] == "via1":
            if ("via1", xy) in occupied:
                raise DesignError("Duplicate Via1 at the same point.", "via1", (cut["id"],))
            occupied.add(("via1", xy))
            c2 = conductors["metal2"].get(xy)
            if c2 is None:
                raise DesignError("Via1 must land where Metal1 and Metal2 meet.", "via1", (cut["id"],))
            uf.join(c1, c2)
            continue
        poly = conductors["poly"].get(xy)
        diff = diffusion(*xy)
        if poly and any(
            xy[1] == y and any(left <= xy[0] <= right for left, right, _ in row) for y, row in rows.values()
        ):
            raise DesignError("Move the contact off the gate channel.", "contact", (cut["id"],))
        if diff:
            target = diff
            uf.join(c1, node(*diff))
        elif poly and xy[0] in columns:
            target = ("poly", columns.index(xy[0]), 0)
            uf.join(c1, poly)
        elif poly:
            strap = next(
                k
                for k, s in enumerate(straps)
                if s.y == xy[1] and uf.root(poly) == uf.root(("poly", columns[s.gates[0]], s.y))
            )
            target = ("strap", strap, 0)
            uf.join(c1, poly)
        else:
            raise DesignError("A contact needs diffusion or poly beneath Metal1.", "contact", (cut["id"],))
        if target in occupied:
            raise DesignError(
                "Use one contact per diffusion section or poly gate in the stick model.",
                "contact",
                (cut["id"],),
            )
        occupied.add(target)
        endpoints.append((cut["id"], target, c1, xy))
    # Resolve labels after all cuts have joined the layers. A label names an existing
    # component. Reusing the label on a different component is an open circuit.
    aliases, pin_roots = {}, {}
    for pin in project["pins"]:
        xy = tuple(pin["at"])
        k = conductors[pin["layer"]].get(xy)
        if k is None:
            raise DesignError(f"Pin {pin['name']} must sit on its metal layer.", "pin", (pin["id"],))
        root = uf.root(k)
        label = pin["name"]
        if root in aliases and aliases[root].casefold() != label.casefold():
            raise DesignError(
                f"Pins {aliases[root]} and {label} are shorted in the drawing.", "short", (pin["id"],)
            )
        if label.casefold() in pin_roots and pin_roots[label.casefold()] != root:
            raise DesignError(f"Pin {label} labels two disconnected nets.", "open", (pin["id"],))
        aliases[root], pin_roots[label.casefold()] = label, root
    for label in project["supplies"].values():
        if label.casefold() not in pin_roots:
            raise DesignError(f"Add the {label} supply pin on its metal route.", "supply")
    next_name = 0

    def net(key):
        nonlocal next_name
        root = uf.root(key)
        if root not in aliases:
            next_name += 1
            aliases[root] = f"@stick{next_name}"
        return aliases[root]

    # A poly piece (gates joined by straps) needs one contact somewhere on it.
    contacted = {uf.root(("poly", *xy)) for _, (kind, *_), _, xy in endpoints if kind in ("poly", "strap")}
    devices = []
    for slot, gate in enumerate(gates):
        g = net(("poly", *gate["a"]))
        if uf.root(("poly", *gate["a"])) not in contacted:
            raise DesignError(
                "This gate has no contact. Metal1 crossing poly does not connect: place a Contact "
                "where the poly and a Metal1 stick cross, between the diffusion rows "
                "(or on a poly strap joined to this gate).",
                "open",
                tuple(gate["parts"]),
            )
        for layer, kind, supply in (("ndiff", "nmos", "ground"), ("pdiff", "pmos", "power")):
            # The gate's own piece of diffusion on each side; a break splits a section into two.
            left = int(slot in breaks[layer])
            s = net(node(layer, slot, left))
            d = net(node(layer, slot + 1, 0))
            b = aliases[pin_roots[project["supplies"][supply].casefold()]]
            devices.append(Device(f"{gate['id']}:{kind}", kind, g, s, d, b))
    landings = [
        Landing(sid, layer, slot, net(key), xy, part) for sid, (layer, slot, part), key, xy in endpoints
    ]
    landed_nets = {c.net.casefold() for c in landings}
    pins = tuple(aliases[root] for root in pin_roots.values())
    for name in pins:
        if name.casefold() not in landed_nets:
            raise DesignError(f"Pin {name} has no contact to a device.", "open")
    # Reject floating pieces of drawn metal so the optimizer never silently drops a route.
    useful_roots = {uf.root(node) for _, _, node, _ in endpoints}
    for stick in project["sticks"]:
        if stick["layer"] in METALS and uf.root((stick["layer"], *stick["a"])) not in useful_roots:
            raise DesignError(
                "This metal stick is disconnected from every device contact.", "open", (stick["id"],)
            )
    metal2_roots = {uf.root(key) for key in conductors["metal2"].values()}
    net_layers = {name: "metal2" if root in metal2_roots else "metal1" for root, name in aliases.items()}
    return Drawing(
        project,
        Circuit(project["name"], pins, devices),
        columns,
        gates,
        landings,
        net_layers=net_layers,
        straps=straps,
        breaks=breaks,
    )


def check(project, schematic_text, top=None):
    """Compare the drawing with the netlist. drawing.dimensions maps every drawn device
    (one per finger) to its schematic device, with W divided over the fingers."""
    drawing = extract_sticks(project)
    expected = parse_schematic(schematic_text, top)
    drawn, fingers = reduce_fingers(drawing.circuit)
    reference, merged = reduce_fingers(expected)
    assignment, names = compare(drawn, reference)
    # Match the reduced graph once, then put the total schematic width back onto
    # the physical gate columns. Each original column still needs its own rectangle.
    drawing.dimensions = {}
    for name, device in assignment.items():
        n = len(fingers[name])
        label = "+".join(merged[device.name])
        for finger in fingers[name]:
            drawing.dimensions[finger] = replace(device, name=label, w=device.w / n, fingers=n)
    check_sizes(drawing)
    return drawing, expected, names


def check_sizes(drawing):
    """Per drawn finger: W and L on the layout grid and at least the FreePDK45 minimum."""
    from .rules import GRID_NM, RULES_NM

    parts = {g["id"]: tuple(g["parts"]) for g in drawing.gates}
    for gate in drawing.gates:
        n, p = (drawing.dimensions[f"{gate['id']}:{kind}"] for kind in ("nmos", "pmos"))
        if n.l != p.l:
            raise DesignError(
                f"{n.name} and {p.name} share a straight poly gate, so they need the same L "
                f"(netlist: {float(n.l):g} and {float(p.l):g} nm).",
                "size",
                parts[gate["id"]],
            )
    for finger, d in drawing.dimensions.items():
        gate = parts[finger.rsplit(":", 1)[0]]
        if d.l % GRID_NM or d.l < RULES_NM["gate_width"]:
            raise DesignError(
                f"{d.name}: L = {float(d.l):g} nm. Use at least {RULES_NM['gate_width']} nm "
                f"on the {GRID_NM} nm grid.",
                "size",
                gate,
            )
        per = (
            f"W over {d.fingers} fingers gives {float(d.w):g} nm per finger"
            if d.fingers > 1
            else f"W = {float(d.w):g} nm"
        )
        if d.w % GRID_NM:
            raise DesignError(
                f"{d.name}: {per}, off the {GRID_NM} nm layout grid."
                + (" Use a finger count that divides W evenly." if d.fingers > 1 else ""),
                "size",
                gate,
            )
        if d.w < RULES_NM["active_width"]:
            raise DesignError(
                f"{d.name}: {per}; diffusion must be at least {RULES_NM['active_width']} nm wide."
                + (" Draw fewer fingers." if d.fingers > 1 else ""),
                "size",
                gate,
            )
