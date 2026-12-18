# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Compile a checked two-row drawing to integer rectangles for CP-SAT."""
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from math import isqrt
from typing import NamedTuple

from ortools.sat.python import cp_model

from .project import DesignError, METALS
from .rules import R, grid

LIMIT = 8000  # grid units in either direction from the anchored NMOS row
CUT_HALF = R["cut"] // 2
# Row cells: half the same-layer spacing from each cell edge (grid units, rounded up).
EDGE_KEEPOUT = {"metal1": -(-R["metal1_space"] // 2), "metal2": -(-R["metal2_space"] // 2),
                "poly": -(-R["field_poly_spacing"] // 2), "active": -(-R["active_spacing"] // 2),
                "contact": -(-R["cut_space"] // 2), "via1": -(-R["cut_space"] // 2)}
PAD_LONG = CUT_HALF + R["enclosure_opposite"]


@dataclass(frozen=True)
class Options:
    """Physical constraints shared by CLI and editor. Lengths are in nm, time in seconds."""

    optimize: bool = False
    timeout: float = 25.0
    rail_layer: str = "auto"
    signal_layer: str = "auto"
    rail_width_nm: float = 130
    cell_height_nm: float | None = None
    row_cell: bool = False  # abuts other cells in rows: edge rails on Metal1, edge keep-outs
    nwell_y_nm: float | None = None  # N-well bottom edge, measured from the cell bottom

    def validate(self):
        """Check values before model construction. Feasibility still depends on the drawing."""
        for key in ("timeout", "rail_width_nm", "cell_height_nm", "nwell_y_nm"):
            value = getattr(self, key)
            if value is None and key in ("cell_height_nm", "nwell_y_nm"):
                continue
            if type(value) not in (int, float):
                raise DesignError(f"Use a numeric value for {key}.")
        for key in ("optimize", "row_cell"):
            if type(getattr(self, key)) is not bool:
                raise DesignError(f"{key} must be true or false.")
        if self.rail_layer not in ("auto", *METALS) or self.signal_layer not in ("auto", "drawn", *METALS):
            raise DesignError("Choose auto, Metal1, or Metal2 (signals also: drawn).")
        if not 0.5 <= self.timeout <= 600:
            raise DesignError("Set a time limit between 0.5 and 600 seconds.")
        rw = grid(self.rail_width_nm, "Rail width")
        if not R["metal1_width"] <= rw <= grid(270):
            raise DesignError("Rail width must be 65–270 nm.", "rail")
        if rw < R["metal2_width"] and self.rail_layer == "metal2":
            raise DesignError("A Metal2 rail must be at least 70 nm wide.", "rail")
        if self.cell_height_nm is not None and not 200 <= self.cell_height_nm <= 10000:
            raise DesignError("Set a cell height from 200 to 10000 nm.", "height")
        if self.cell_height_nm is not None:
            grid(self.cell_height_nm, "Cell height")
        if self.row_cell and self.rail_layer == "metal2":
            raise DesignError("Row cells use Metal1 rails on the cell edges. Choose Metal1 or Auto rails.", "rail")
        if self.nwell_y_nm is not None:
            y = grid(self.nwell_y_nm, "N-well edge")
            if y <= 0 or (self.cell_height_nm is not None and y >= grid(self.cell_height_nm)):
                raise DesignError("The N-well edge must lie inside the cell height.", "well")

    def families(self):
        """Return ordered (rail layer, signal policy) pairs for the search.

        Auto prefers Metal2 rails and signals on their drawn layers. A row or narrow rails can rule
        out Metal2. With optimize off, the first usable pair still gets an area search.
        """
        self.validate()
        power = [self.rail_layer] if self.rail_layer != "auto" else ["metal2", "metal1"]
        if self.row_cell:
            power = ["metal1"]
        # "drawn": each signal net is routed on the layer its drawn route uses (Metal2 if any).
        signal = [self.signal_layer] if self.signal_layer != "auto" else ["drawn", "metal1", "metal2"]
        grid_width = grid(self.rail_width_nm)
        variants = [(a, b) for a in power for b in signal if grid_width >= R[a + "_width"]]
        return variants if self.optimize else variants[:1]


@dataclass(frozen=True)
class Rect:
    """A symbolic rectangle. Its edges can be constants or CP-SAT expressions in grid steps."""

    layer: str
    x0: object
    y0: object
    x1: object
    y1: object
    net: str = ""
    rail: bool = False


class Terminal(NamedTuple):
    """Centre of a contact or via. Signal terminals in one group share a horizontal track."""

    name: str
    net: str
    x: object
    y: object
    group: str
    col: int | None = None  # 2*section for diffusion contacts, 2*gate+1 for poly contacts


# Terminals whose drawn columns differ by at least this many are at least 92 grid units apart
# in x (contacts keep 27 from the poly, poly tabs 45 from the next gate, gates are >= 20 long),
# so their pads, cuts and straps (half-width <= PAD_LONG) clear every spacing rule horizontally.
FAR_COLUMNS = 3


@dataclass
class LayoutSolution:
    """One concrete placement in grid steps, with area in steps squared. Verification follows."""

    rects: list[dict]
    bounds: tuple[int, int, int, int]
    area: int
    pins: dict
    taps: dict
    well_edges: tuple[int, int]
    power_layer: str
    signal_layer: str


class Model:
    """Place a checked drawing for one choice of power and signal routing.

    Construction adds constraints to m. Search in engine.py runs CP-SAT, checks the masks and may
    exclude a placement or change the objective before solving again.
    """

    def __init__(self, drawing, expected, net_names, options, power_layer, signal_layer):
        self.m = cp_model.CpModel()
        self.vars = []
        self.shapes = []
        self.anchor = {}  # id(shape) -> drawn column, for terminal-anchored metal and cuts
        self.markers = {}
        self.branches = []  # signal wires from a contact to its track (see wire below)
        self.shortest_stubs = []  # per comb net: its shortest contact-to-trunk stub
        self.taps = {}
        self.uid = 0
        self.power_layer = power_layer
        self.signal_layer = signal_layer
        self.drawing = drawing
        self.expected = expected
        self.net_names = net_names
        self.drawn_layers = {self.canonical(n): layer for n, layer in drawing.net_layers.items()}
        self.supply = {role: self.canonical(name) for role, name in drawing.project["supplies"].items()}
        self.build(options)

    def canonical(self, name):
        """Use the schematic net spelling where the graph match supplies a correspondence."""
        return next((p for p in self.expected.pins if p.casefold() == name.casefold()),
                    self.net_names.get(name, name))

    def layer_of(self, net):
        """Resolve the signal policy per net. A mixed drawn route uses Metal2 for the connection."""
        if self.signal_layer == "drawn":
            return self.drawn_layers.get(net, "metal1")
        return self.signal_layer

    def integer(self, name, lo=-LIMIT, hi=LIMIT):
        """Record a placement decision so search can replay or exclude the entire assignment."""
        x = self.m.new_int_var(lo, hi, name)
        self.vars.append(x)
        return x

    def extent(self, how, values):
        """Constrain a derived edge to the minimum or maximum of variable coordinates."""
        self.uid += 1
        z = self.m.new_int_var(-4 * LIMIT, 4 * LIMIT, f"{how}_{self.uid}")
        getattr(self.m, f"add_{how}_equality")(z, list(values))
        return z

    def lower(self, a, b):
        return self.extent("min", (a, b))

    def upper(self, a, b):
        return self.extent("max", (a, b))

    def rect(self, layer, x0, y0, x1, y1, net="", rail=False):
        """Register a shape for export and forbid zero or negative dimensions."""
        result = Rect(layer, x0, y0, x1, y1, net, rail)
        self.shapes.append(result)
        self.m.add(x1 > x0)
        self.m.add(y1 > y0)
        return result

    def box(self, layer, x, y, hx, hy, net="", col=None):
        """Centre a rectangle on a terminal. hx and hy are half sizes, col enables spacing pruning."""
        shape = self.rect(layer, x - hx, y - hy, x + hx, y + hy, net)
        if col is not None:
            self.anchor[id(shape)] = col
        return shape

    def needs_spacing(self, a, b):
        """Keep the pair unless fixed column order already proves horizontal clearance."""
        ca, cb = self.anchor.get(id(a)), self.anchor.get(id(b))
        return ca is None or cb is None or abs(ca - cb) < FAR_COLUMNS

    def enclosure(self, cut, outer, spacing):
        """Keep the cut at least spacing steps inside all four edges of the outer rectangle."""
        self.m.add(cut.x0 >= outer.x0 + spacing)
        self.m.add(cut.y0 >= outer.y0 + spacing)
        self.m.add(cut.x1 <= outer.x1 - spacing)
        self.m.add(cut.y1 <= outer.y1 - spacing)

    def separated(self, a, b, d, unless=None):
        """Exact Euclidean rectangle clearance in integer grid units (not enforced when `unless` holds)."""
        dx = self.extent("max", (0, a.x0 - b.x1, b.x0 - a.x1))
        dy = self.extent("max", (0, a.y0 - b.y1, b.y0 - a.y1))
        self.uid += 1
        capped = self.m.new_int_var(0, d, f"dx_{self.uid}")
        req = self.m.new_int_var(0, d, f"dy_{self.uid}")
        self.m.add_min_equality(capped, [dx, d])
        # For a given horizontal gap, the remaining vertical gap is
        # ceil(sqrt(d² - dx²)). Cap dx at d so every larger gap maps to zero.
        squares = [d*d - x*x for x in range(d + 1)]
        values = [isqrt(v) + (isqrt(v)**2 < v) for v in squares]
        self.m.add_element(capped, values, req)
        clear = self.m.add(dy >= req)
        if unless is not None:
            clear.only_enforce_if(unless.Not())

    def poly_clear(self, a, b, same_net):
        """Poly of different nets keeps field spacing; poly of one net may instead overlap (one
        polygon), but never stops short of it, which would leave a notch."""
        if not same_net:
            self.separated(a, b, R["field_poly_spacing"])
            return
        self.uid += 1
        merged = self.m.new_bool_var(f"poly_merged_{self.uid}")
        for overlap in (a.x0 < b.x1, b.x0 < a.x1, a.y0 <= b.y1, b.y0 <= a.y1):
            self.m.add(overlap).only_enforce_if(merged)
        self.separated(a, b, R["field_poly_spacing"], unless=merged)

    def landing_pad(self, layer, terminal):
        """Let the solver choose which opposite pair of edges gets the long metal enclosure."""
        base = R[layer + "_width"] // 2
        flip = self.integer(f"{layer}_{terminal.name}_horizontal_{len(self.shapes)}", 0, 1)
        hx = base + (PAD_LONG - base) * flip
        hy = PAD_LONG - (PAD_LONG - base) * flip
        self.box(layer, terminal.x, terminal.y, hx, hy, terminal.net, terminal.col)

    def horizontal(self, layer, net, x0, x1, y):
        half = R[layer + "_width"] // 2
        return self.rect(layer, self.lower(x0, x1) - half, y - half, self.upper(x0, x1) + half, y + half, net)

    def vertical(self, layer, net, x, y0, y1, col=None):
        half = R[layer + "_width"] // 2
        shape = self.rect(layer, x - half, self.lower(y0, y1) - half, x + half, self.upper(y0, y1) + half, net)
        if col is not None:
            self.anchor[id(shape)] = col
        return shape

    def sizes(self):
        """Per-gate NMOS and PMOS widths and the shared gate lengths, in grid units."""
        by_row = {"nmos": [], "pmos": []}
        lengths = []
        for gate in self.drawing.gates:
            pair = [self.drawing.dimensions[f"{gate['id']}:{kind}"] for kind in ("nmos", "pmos")]
            lengths.append(grid(pair[0].l))  # equal L, on the grid, above the minimum: design.check_sizes
            for device in pair:
                w = grid(device.w)
                by_row[device.kind].append(w)
        return by_row["nmos"], by_row["pmos"], lengths

    def diffusion_row(self, gates, widths, bottom, top, edge, breaks=()):
        """Active for one row: each gate is exactly its device W, aligned on the outer edge
        (bottom for NMOS, top for PMOS). Between gates of different W the section steps,
        and the wider part stays poly_to_active clear of the narrower gate's poly.
        A section in `breaks` is two pieces of active, active_spacing apart, each extending
        gate_active_enclosure past its gate.
        Returns, per diffusion section, the boxes contacts land in: one shared by its adjacent
        devices, or the left and right piece of a break."""
        m = self.m
        span = (lambda h: (bottom, bottom + h)) if top is None else (lambda h: (top - h, top))
        for (gx, gr), w in zip(gates, widths):
            y0, y1 = span(w)
            self.rect("active", gx, y0, gr, y1)
        common = []
        for s in range(len(gates) + 1):
            x0 = 0 if s == 0 else gates[s-1][1]
            x1 = edge if s == len(gates) else gates[s][0]
            left = widths[s-1] if s > 0 else widths[0]
            right = widths[s] if s < len(gates) else widths[-1]
            if s in breaks:
                self.uid += 1
                lx = self.integer(f"active_break_{self.uid}_left")
                rx = self.integer(f"active_break_{self.uid}_right")
                m.add(lx >= x0 + R["gate_active_enclosure"])
                m.add(rx <= x1 - R["gate_active_enclosure"])
                m.add(rx - lx >= R["active_spacing"])
                pieces = []
                for a, b_, w in ((x0, lx, left), (rx, x1, right)):
                    y0, y1 = span(w)
                    self.rect("active", a, y0, b_, y1)
                    pieces.append(Rect("", a, y0, b_, y1))
                common.append(pieces)
                continue
            if left == right:
                y0, y1 = span(left)
                self.rect("active", x0, y0, x1, y1)
            else:
                self.uid += 1
                split = self.integer(f"active_step_{self.uid}")
                ly0, ly1 = span(left)
                ry0, ry1 = span(right)
                self.rect("active", x0, ly0, split, ly1)
                self.rect("active", split, ry0, x1, ry1)
                # Field poly of the narrow gate keeps poly_to_active from the wide part;
                # the wide gate keeps its full-width source/drain extension.
                if left < right:
                    m.add(split >= x0 + R["poly_to_active"])
                    m.add(split <= x1 - R["gate_active_enclosure"])
                else:
                    m.add(split <= x1 - R["poly_to_active"])
                    m.add(split >= x0 + R["gate_active_enclosure"])
            y0, y1 = span(min(left, right))
            common.append([Rect("", x0, y0, x1, y1)])
        return common

    def build(self, options):
        """Anchor the NMOS row at (0, 0) and build the cell around it.

        Gate order and contact targets come from the drawing. The solver chooses physical
        coordinates, including the cell edges, so the bottom and left edges can be negative.
        """
        m, var = self.m, self.integer
        n_widths, p_widths, lengths = self.sizes()
        n_width, p_width = max(n_widths), max(p_widths)
        well = R["well_enclosure"]
        b, t = var("cell_bottom", -LIMIT, -well), var("cell_top", 1, LIMIT)
        l, r = var("cell_left", -LIMIT, -well), var("cell_right", 1, LIMIT)
        p0 = var("pmos_y", 1, LIMIT)
        p1 = p0 + p_width
        edge = var("active_right", 1, LIMIT)
        pw_end = var("pwell_top", n_width + well, LIMIT)
        nw_start = var("nwell_bottom", n_width + well, LIMIT)
        # The wells abut: Calibre's Well.2 (EXTERNAL nwell pwell < 0.225) never measures touching
        # wells. Each row's active keeps the 55 nm enclosure to the boundary with the other well
        # (the deck merges the wells for Active.3, but n+ touching the N-well would short to it).
        m.add(pw_end == nw_start)
        if options.nwell_y_nm is not None:
            m.add(nw_start - b == grid(options.nwell_y_nm))
        m.add(nw_start <= p0 - well)
        m.add(pw_end - b >= R["well_width"])
        m.add(t - nw_start >= R["well_width"])
        m.add(t >= p1 + well)
        self.bounds = (l, b, r, t)
        self.well_edges = (pw_end, nw_start)
        self.rect("pwell", l, b, r, pw_end)
        self.rect("nwell", l, nw_start, r, t)
        self.rect("vtg", l, b, r, pw_end)
        self.rect("vtg", l, nw_start, r, t)
        # Row bounding boxes, for clearances to taps and poly tabs; the drawn
        # active is built per gate and per section once the gates are placed.
        na = Rect("", 0, 0, edge, n_width)
        pa = Rect("", 0, p0, edge, p1)
        m.add(r >= edge + well)

        # Preserve left-to-right gate order. The NMOS and PMOS at each index
        # share a continuous poly column, so their gate net and L must agree.
        gate_nets = [self.canonical(self.drawing.circuit.devices[2*i].g) for i in range(len(lengths))]
        pta, strap_lo = R["poly_to_active"], R["gate_width"] // 2
        strap_hi = R["gate_width"] - strap_lo
        strap_y = [var(f"strap{k}_y") for k in range(len(self.drawing.straps))]
        for k, strap in enumerate(self.drawing.straps):
            y = strap_y[k]
            if strap.region == "below":
                m.add(y + strap_hi <= -pta)
            elif strap.region == "above":
                m.add(y - strap_lo >= p1 + pta)
            else:
                m.add(y - strap_lo >= n_width + pta)
                m.add(y + strap_hi <= p0 - pta)
            for j in range(k):  # straps on one side that overlap in x keep their drawn order
                other = self.drawing.straps[j]
                if other.region == strap.region and other.gates[0] <= strap.gates[-1] \
                        and strap.gates[0] <= other.gates[-1] and other.y < strap.y:
                    m.add(strap_y[j] < y)
        gates, poly = [], []
        for i, length in enumerate(lengths):
            gx = var(f"gate{i}_left", R["gate_active_enclosure"], LIMIT)
            gr = gx + length
            m.add(edge >= gr + R["gate_active_enclosure"])
            if gates:
                m.add(gx >= gates[-1][1] + R["gate_spacing"])
            gates.append((gx, gr))
            # A gate joined to a strap below or above the rows runs on to it.
            lows = [strap_y[k] - strap_lo for k, s_ in enumerate(self.drawing.straps)
                    if s_.region == "below" and i in s_.gates]
            highs = [strap_y[k] + strap_hi for k, s_ in enumerate(self.drawing.straps)
                     if s_.region == "above" and i in s_.gates]
            y0 = self.extent("min", [-R["endcap"], *lows]) if lows else -R["endcap"]
            y1 = self.extent("max", [p1 + R["endcap"], *highs]) if highs else p1 + R["endcap"]
            poly.append(self.rect("poly", gx, y0, gr, y1, gate_nets[i]))
        straps = []  # (rect, net, joined gates)
        for k, strap in enumerate(self.drawing.straps):
            net = gate_nets[strap.gates[0]]
            rect = self.rect("poly", gates[strap.gates[0]][0], strap_y[k] - strap_lo,
                             gates[strap.gates[-1]][1], strap_y[k] + strap_hi, net)
            straps.append((rect, net, set(strap.gates)))
        breaks = self.drawing.breaks or {}
        sections = {"ndiff": self.diffusion_row(gates, n_widths, 0, None, edge, breaks.get("ndiff", ())),
                    "pdiff": self.diffusion_row(gates, p_widths, None, p1, edge, breaks.get("pdiff", ()))}

        contacts, terminals, tabs = [], [], []  # contacts: (cut, slot of the gate it lands on, or None)
        strap_tabs = []  # (strap index, tab)
        tap_active = []
        # Each well gets its own body contact, even if the drawing only shows
        # the supply pins. These taps double as the exported supply label sites.
        for key, base, top, net in (("ground", b, pw_end, self.supply["ground"]),
                                    ("power", nw_start, t, self.supply["power"])):
            x, y = var(f"{key}_tap_x"), var(f"{key}_tap_y")
            tap = self.box("active", x, y, R["active_width"]//2, R["active_width"]//2, net)
            m.add(tap.x0 >= l + well); m.add(tap.x1 <= r - well)
            m.add(tap.y0 >= base + well); m.add(tap.y1 <= top - well)
            tap_active.append(tap)
            self.taps[key] = (x, y)
            term = Terminal(f"{key}_tap", net, x, y, key)
            terminals.append(term)
            k = self.box("contact", x, y, CUT_HALF, CUT_HALF, net)
            contacts.append((k, None))
            # make_geometry cuts the opposite implant around each tap and
            # extends the cutout if it would otherwise leave a narrow sliver.
            self.markers[net] = term
        for a, b_ in combinations([na, pa, *tap_active], 2):
            self.separated(a, b_, R["active_spacing"])

        # A landing fixes what the cut touches. A poly tab widens the gate or
        # strap locally to enclose the cut without changing transistor length.
        for i, landing in enumerate(self.drawing.landings):
            x, y = var(f"contact{i}_x"), var(f"contact{i}_y")
            net = self.canonical(landing.net)
            col = {"poly": 2*landing.slot + 1, "strap": None}.get(landing.target, 2*landing.slot)
            cut = self.box("contact", x, y, CUT_HALF, CUT_HALF, net, col)
            contacts.append((cut, landing.slot if landing.target == "poly" else
                             ("strap", landing.slot) if landing.target == "strap" else None))
            if landing.target == "strap":
                rect = straps[landing.slot][0]
                half = CUT_HALF + R["contact_poly"]
                m.add(y == strap_y[landing.slot])
                m.add(x >= rect.x0); m.add(x <= rect.x1)
                tab = self.box("poly", x, y, half, half, net)
                strap_tabs.append((landing.slot, tab))
                for a in [na, pa, *tap_active]:
                    self.separated(tab, a, pta)
                group = "poly"
            elif landing.target == "poly":
                gx, gr = gates[landing.slot]
                half = CUT_HALF + R["contact_poly"]
                # Between the rows, at any height: poly carries the input vertically, so the
                # contacts of different inputs may sit at different heights, as in the drawing.
                # (poly_to_active clearance to both rows is added below.)
                m.add(y - half >= n_width)
                m.add(y + half <= p0)
                tab = self.rect("poly", self.lower(gx, x-half), y-half, self.upper(gr, x+half), y+half, net)
                tabs.append((landing.slot, tab))
                for a in [na, pa, *tap_active]:
                    self.separated(tab, a, R["poly_to_active"])
                group = "poly"
            else:
                self.enclosure(cut, sections[landing.target][landing.slot][landing.part], R["contact_active"])
                clearance = CUT_HALF + R["contact_to_poly"]
                if landing.slot > 0:
                    m.add(x >= gates[landing.slot-1][1] + clearance)
                if landing.slot < len(gates):
                    m.add(x <= gates[landing.slot][0] - clearance)
                group = "lower" if landing.target == "ndiff" else "upper"
            term = Terminal(f"contact{i}", net, x, y, group, col)
            terminals.append(term)
            if net in self.expected.pins:
                self.markers.setdefault(net, term)
        for i, tab in tabs:
            for j, g in enumerate(poly):
                if i != j:
                    self.separated(tab, g, R["field_poly_spacing"])
        for (i, tab1), (j, tab2) in combinations(tabs, 2):
            if i != j:
                self.separated(tab1, tab2, R["field_poly_spacing"])
        for g in poly:
            for a in tap_active:
                self.separated(g, a, R["poly_to_active"])
        # Straps and contacts on straps against the rest of the poly. A strap overlaps the gates it
        # joins and its own contacts' tabs by construction; other poly of its net may merge with it.
        # Entries: (shape, net, owning strap, gates the shape is built onto).
        strap_poly = [(rect, net, k, joined) for k, (rect, net, joined) in enumerate(straps)]
        strap_poly += [(tab, straps[k][1], k, set()) for k, tab in strap_tabs]
        for n_, (shape, net, owner, joined) in enumerate(strap_poly):
            for a in tap_active:
                self.separated(shape, a, pta)
            for j, g in enumerate(poly):
                if j not in joined:
                    self.poly_clear(shape, g, net == gate_nets[j])
            for j, tab in tabs:
                self.poly_clear(shape, tab, net == gate_nets[j])
            for other, net2, owner2, _ in strap_poly[n_ + 1:]:
                if owner != owner2:
                    self.poly_clear(shape, other, net == net2)
        for cut, own in contacts:  # a gate contact sits on its own gate's poly and tab
            for j, shape in [*enumerate(poly), *tabs]:
                if j != own and not (isinstance(own, tuple) and gate_nets[j] == cut.net):
                    self.separated(cut, shape, R["contact_to_poly"])
            for shape, net, *_ in strap_poly:  # a contact on poly may sit on poly of its own net
                if not (own is not None and net == cut.net):
                    self.separated(cut, shape, R["contact_to_poly"])
        for (a, _), (b_, _) in combinations(contacts, 2):
            if self.needs_spacing(a, b_):
                self.separated(a, b_, R["cut_space"])

        self._route_metals(options, terminals)
        self._constrain_edges(options)
        self._set_objectives(options)

    def _route_metals(self, options, terminals):
        """Connect supplies to full-width rails and collect other contacts by signal net.

        Every contact starts on Metal1. Add Via1 where the selected rail or signal layer needs it. A
        single signal contact needs only its pad.
        """
        m, var = self.m, self.integer
        l, b, r, t = self.bounds
        rail_y = {net: var(f"{role}_rail_y") for role, net in self.supply.items()}
        rail_h = grid(options.rail_width_nm)
        if options.row_cell:  # rails centred on the bottom and top edges, shared with the next row
            m.add(rail_y[self.supply["ground"]] == b)
            m.add(rail_y[self.supply["power"]] == t)
        for net, y in rail_y.items():
            self.rect(self.power_layer, l, y - rail_h//2, r, y + rail_h-rail_h//2, net, True)
        m.add(rail_y[self.supply["ground"]] < rail_y[self.supply["power"]])
        by_net = defaultdict(list)
        vias = []
        for term in terminals:
            self.landing_pad("metal1", term)
            if term.net in rail_y:
                end = rail_y[term.net]
                self.vertical("metal1", term.net, term.x, term.y, end, term.col)
                if self.power_layer == "metal2":
                    upper = Terminal(term.name + "_via", term.net, term.x, end, term.group, term.col)
                    self.landing_pad("metal1", upper)
                    vias.append(self.box("via1", term.x, end, CUT_HALF, CUT_HALF, term.net, term.col))
                    m.add(term.x >= l + PAD_LONG)
                    m.add(r >= term.x + PAD_LONG)
            else:
                by_net[term.net].append(term)
        for n, (net, terms) in enumerate(sorted(by_net.items())):
            if len(terms) > 1:
                for term in terms:
                    if self.layer_of(net) == "metal2":
                        vias.append(self.box("via1", term.x, term.y, CUT_HALF, CUT_HALF, net, term.col))
                        self.landing_pad("metal2", term)
                self.connect_signal(n, net, terms)
        for a, b_ in combinations(vias, 2):
            if self.needs_spacing(a, b_):
                self.separated(a, b_, R["cut_space"])
        for metal in METALS:
            metal_shapes = [s for s in self.shapes if s.layer == metal]
            for a, b_ in combinations(metal_shapes, 2):
                if a.net != b_.net and self.needs_spacing(a, b_):
                    # Only rails are wide enough by construction. Check merged wires in the GDS deck.
                    wide_pair = rail_h > grid(90) and a.rail and b_.rail
                    space = R["wide_metal_spacing"] if wide_pair else R[metal + "_space"]
                    self.separated(a, b_, space)

    def _constrain_edges(self, options):
        """Keep standalone shapes inside the cell. Row cells share edge rails with neighbours."""
        m = self.m
        l, b, r, t = self.bounds
        rail_h = grid(options.rail_width_nm)
        supplies = set(self.supply.values())
        below, above = rail_h // 2, rail_h - rail_h // 2
        for shape in self.shapes:
            if not options.row_cell:
                m.add(shape.x0 >= l); m.add(shape.x1 <= r)
                m.add(shape.y0 >= b); m.add(shape.y1 <= t)
            elif shape.rail or shape.layer in ("pwell", "nwell", "vtg"):
                m.add(shape.x0 >= l); m.add(shape.x1 <= r)
                m.add(shape.y0 >= b - below); m.add(shape.y1 <= t + above)
            else:
                # Half the layer spacing from every edge, so any neighbour can abut.
                k = EDGE_KEEPOUT[shape.layer]
                m.add(shape.x0 >= l + k); m.add(shape.x1 <= r - k)
                if shape.layer == "metal1" and shape.net in supplies:
                    m.add(shape.y0 >= b - below); m.add(shape.y1 <= t + above)  # straps into the rail
                else:
                    m.add(shape.y0 >= b + k); m.add(shape.y1 <= t - k)

    def _set_objectives(self, options):
        """Minimise boundary area first. Save the wire cost for a later fixed-area search."""
        m, var = self.m, self.integer
        l, b, r, t = self.bounds
        width = var("width", 1, LIMIT*2)
        height = var("height", 1, LIMIT*2)
        m.add(width == r - l)
        m.add(height == t - b)
        if options.cell_height_nm is not None:
            m.add(height == grid(options.cell_height_nm))
        self.area = m.new_int_var(1, (LIMIT*2)**2, "area")
        m.add_multiplication_equality(self.area, [width, height])
        m.minimize(self.area)
        # Second objective (engine.Search.polish, with the area fixed): the half-perimeter sum of
        # the in-cell metal and poly. Pads have the same half-perimeter in both orientations, so
        # only wire lengths change it. Signal metal and poly count double: their length adds load
        # and resistance, so the heuristic gives supply straps a lower weight. Ties go to
        # straight wires: a branch from a contact to its track counts once more (else a track just
        # beside its contact would cost the same, the trunk shortening by what the branch adds),
        # and each net's shortest stub to its trunk counts once more (else the trunk could sit
        # anywhere between its contacts at the same cost, instead of under one of them).
        supplies = set(self.supply.values())
        branches = {id(s) for s in self.branches}
        weight = lambda s: (1 if s.layer in METALS and s.net in supplies else 2) + (id(s) in branches)
        self.wire = cp_model.LinearExpr.sum([weight(s) * ((s.x1 - s.x0) + (s.y1 - s.y0)) for s in self.shapes
                                             if (s.layer in METALS and not s.rail) or s.layer == "poly"]
                                            + self.shortest_stubs)

    def connect_signal(self, index, net, terms):
        """A comb with a shared vertical trunk and one branch per terminal row."""
        layer = self.layer_of(net)
        xs = self.integer(f"signal{index}_trunk")
        group_tracks, stubs = {}, []
        for group in sorted({t.group for t in terms}):
            y = self.integer(f"signal{index}_{group}_track")
            group_tracks[group] = y
            for term in (t for t in terms if t.group == group):
                self.branches.append(self.vertical(layer, net, term.x, term.y, y, term.col))
                stub = self.horizontal(layer, net, term.x, xs, y)
                stubs.append(stub.x1 - stub.x0)
        self.shortest_stubs.append(self.extent("min", stubs))
        if len(group_tracks) > 1:
            ys = list(group_tracks.values())
            ymin, ymax = self.extent("min", ys), self.extent("max", ys)
            self.vertical(layer, net, xs, ymin, ymax)

    def exclude(self, solver):
        """Forbid this exact placement after a failed GDS check, leaving other placements available."""
        self.m.add_forbidden_assignments(self.vars, [[solver.value(v) for v in self.vars]])

    def result(self, solver):
        """Evaluate the symbolic shapes and pin centres before handing them to geometry.py."""
        val = solver.value
        return LayoutSolution(
            [{"layer": s.layer, "box": [val(s.x0), val(s.y0), val(s.x1), val(s.y1)],
              "net": s.net, "rail": s.rail} for s in self.shapes],
            tuple(val(n) for n in self.bounds), val(self.area),
            {p: (val(t.x), val(t.y)) for p, t in self.markers.items()},
            {k: (val(x), val(y)) for k, (x, y) in self.taps.items()},
            tuple(val(v) for v in self.well_edges), self.power_layer, self.signal_layer)
