# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Independent extraction and design-rule checks from exported GDSII."""
from decimal import Decimal
from pathlib import Path

import klayout.db as db

from .deck import FreePDK45_drc as freepdk
from .deck.klayout_drc import Deck
from .design import Circuit, DesignError, Device, compare, reduce_fingers
from .rules import LAYERS, RULES_NM


def decimal_nm(um):
    """Remove floating-point noise from KLayout dimensions before comparing decimal W/L."""
    # W/L are on the manufacturing grid, and KLayout reports microns as float.
    return Decimal(str(round(um * 1000, 6))).normalize()


def extract(ly):
    """Recover MOS devices and nets from physical overlaps in a KLayout layout.

    Return the common Circuit plus the native netlist and its owning extraction engine. Keep the
    engine alive while writing the extracted SPICE.
    """
    top = ly.top_cell()
    engine = db.LayoutToNetlist(db.RecursiveShapeIterator(ly, top, []))
    ls = {k: engine.make_layer(ly.layer(v, 0), k) for k, v in LAYERS.items()}
    a, p, pw, nw = [ls[k] for k in ("active", "poly", "pwell", "nwell")]
    # Active with the opposite implant to its well forms a device. Matching
    # implant and well types identify body taps instead.
    nd = a & pw & ls["nimplant"]
    pd = a & nw & ls["pimplant"]
    bulk_p = a & pw & ls["pimplant"]
    bulk_n = a & nw & ls["nimplant"]
    # Removing the poly channel separates source and drain on continuous active.
    nsd, psd = nd-p, pd-p
    for name, region in [("nsd", nsd), ("psd", psd), ("ptap", bulk_p), ("ntap", bulk_n)]:
        engine.register(region, name)
    for kind, diff, sd, well in [("nmos", nd, nsd, pw), ("pmos", pd, psd, nw)]:
        engine.extract_devices(db.DeviceExtractorMOS4Transistor(kind.upper()),
                               {"SD": sd, "G": diff&p, "W": well, "tS": sd, "tD": sd, "tG": p, "tB": well})
    for region in [p, nsd, psd, pw, nw, bulk_p, bulk_n, ls["contact"], ls["metal1"], ls["via1"], ls["metal2"]]:
        engine.connect(region)
    for region in [p, nsd, psd, bulk_p, bulk_n, ls["metal1"]]:
        engine.connect(region, ls["contact"])
    engine.connect(bulk_p, pw)
    engine.connect(bulk_n, nw)
    engine.connect(ls["metal1"], ls["via1"])
    engine.connect(ls["via1"], ls["metal2"])
    engine.extract_netlist()
    netlist = engine.netlist()
    netlist.make_top_level_pins()
    circuit = netlist.circuit_by_name(top.name)
    if circuit is None:
        raise DesignError("No circuit could be extracted from the GDS.", "lvs")
    devices = []
    for i, d in enumerate(circuit.each_device(), 1):
        def terminal(t):
            node = d.net_for_terminal(t)
            return node.expanded_name() if node else "@unconnected"

        devices.append(Device(f"M{i}", d.device_class().name.lower(), terminal("G"), terminal("S"),
                              terminal("D"), terminal("B"), decimal_nm(d.parameter("W")),
                              decimal_nm(d.parameter("L"))))
    ports = tuple(circuit.net_for_pin(p.id()).expanded_name() for p in circuit.each_pin()
                  if circuit.net_for_pin(p.id()) is not None)
    return Circuit(top.name, ports, devices), netlist, engine


def supplemental(ly, rails):
    """Check merged geometry and optional rail coverage beyond the bundled rule deck.

    Rail rectangles use the layout's database units. Return issues and the vertical well gap in nm
    for the two-row report.
    """
    top = ly.top_cell()
    q = lambda value: round(value / 1000 / ly.dbu)
    rr = {name: db.Region(top.begin_shapes_rec(ly.layer(layer, 0))).merged() for name, layer in LAYERS.items()}
    a,p,pw,nw,ni,pi,co,via,m1,m2 = (rr[k] for k in
        ("active","poly","pwell","nwell","nimplant","pimplant","contact","via1","metal1","metal2"))
    issues = []

    def fail_if(rule, message, result):
        if not result.is_empty():
            issues.append({"rule": rule, "message": message})

    gap = (nw.bbox().bottom-pw.bbox().top) * ly.dbu * 1000  # reported; meaningful for one cell
    # As in Calibre's EXTERNAL check: wells may touch; only separated wells need 225 nm.
    fail_if("WELL.2", f"Separate P- and N-wells are closer than {RULES_NM['well_gap']:g} nm.",
            db.EdgePairs([e for e in pw.separation_check(nw, q(RULES_NM["well_gap"])).each() if e.distance() > 0]))
    fail_if("WELL.1", "The wells overlap.", pw&nw)
    for well in [pw, nw]:
        fail_if("WELL.4", "A well is narrower than 200 nm.", well.width_check(q(200)))
    fail_if("VT.1", "VTG differs from the well region.", rr["vtg"] ^ (pw|nw))
    fail_if("ACTIVE.3", "An active shape lacks 55 nm of well enclosure.", a.sized(q(55))-(pw|nw))
    # Stricter than the deck, which merges the wells: n+/p+ near the other well can short to it.
    fail_if("WELL.EDGE", "An active is closer than 55 nm to the opposite well.",
            ((a & pw).sized(q(55)) & nw) | ((a & nw).sized(q(55)) & pw))
    fail_if("IMPLANT.5", "The two implant types overlap.", ni&pi)
    fail_if("IMPLANT", "Active is missing its implant.", a-(ni|pi))
    implant = (ni | pi).merged()  # the deck checks both implant types as one layer
    fail_if("IMPLANT.3", "Implant width is below 45 nm.", implant.width_check(q(45)))
    fail_if("IMPLANT.4", "Implant spacing is below 45 nm.", implant.space_check(q(45)))

    gate = a & p
    fail_if("POLY.2", "Gate spacing is below 140 nm.", gate.space_check(q(140)))
    for g in gate.each():
        b = g.bbox()
        cap = RULES_NM["endcap"]
        fail_if("POLY.3", f"A gate lacks its {cap:g} nm endcap.",
                db.Region(db.Box(b.left, b.bottom-q(cap), b.right,b.top+q(cap)))-p)
        fail_if("POLY.4", "A gate lacks the active extension.",
                db.Region(db.Box(b.left-q(70),b.bottom,b.right+q(70),b.top))-a)
    fail_if("CONTACT.3", "A contact does not connect active or poly to Metal1.", co-((a|p)&m1))
    fail_if("CONTACT.4/5", "A contact lacks 5 nm lower-layer enclosure.", co.sized(q(5))-(a|p))
    for cuts in [co, via]:
        for c in cuts.each():
            if not c.is_box() or c.bbox().width() != q(65) or c.bbox().height() != q(65):
                issues.append({"rule": "CUT.1", "message": "A contact or Via1 is not 65 × 65 nm."})
    for cuts, metal, rule in [(co,m1,"METAL1.3"), (via,m1,"METAL1.4"), (via,m2,"METAL2.3")]:
        for cut in cuts.each():
            bb = cut.bbox()
            hor = db.Region(db.Box(bb.left-q(35),bb.bottom,bb.right+q(35),bb.top))
            ver = db.Region(db.Box(bb.left,bb.bottom-q(35),bb.right,bb.top+q(35)))
            if not (hor-metal).is_empty() and not (ver-metal).is_empty():
                issues.append({"rule": rule, "message": "A cut lacks 35 nm metal enclosure on opposite sides."})
    for layer, bounds in rails:
        rail = db.Region(db.Box(*bounds))
        metal = rr[layer]
        fail_if("RAIL", "The generated power rail is incomplete.", rail-metal)
    return issues, gap


def verify_gds(path, expected, rails=()):
    """Run the deck, supplemental rules and a dimension-aware circuit match on one GDS top.

    Write the deck database next to the GDS and extracted SPICE on a successful match. The returned
    issues also include failures outside the deck.
    """
    path = Path(path)
    lyrdb = path.with_suffix(".lyrdb")
    deck = Deck(str(path), str(lyrdb), freepdk.DESCRIPTION, mode=freepdk.MODE, threads=1, quiet=True)
    if len(deck.layout.top_cells()) != 1:
        raise DesignError("Verify a GDS file containing a single top cell.", "gds")
    freepdk.drc(deck)
    deck.write()
    issues = [{"rule": deck.rdb.category_by_id(item.category_id()).name(),
               "message": " ".join(str(v) for v in item.each_value())}
              for item in deck.rdb.each_item()]
    ly = db.Layout()
    ly.read(str(path))
    supplemental_issues, gap = supplemental(ly, rails)
    drc_count = len(issues) + len(supplemental_issues)
    issues.extend(supplemental_issues)
    try:
        actual, netlist, engine = extract(ly)
        compare(reduce_fingers(actual)[0], reduce_fingers(expected)[0], dimensions=True)
        lvs_pass = True
        netlist.write(str(path.with_suffix(".extracted.spice")), db.NetlistSpiceWriter())
    except (DesignError, RuntimeError) as exc:
        issues.append({"rule": "CONNECTIVITY", "message": str(exc)})
        lvs_pass = False
        actual = None
    b = ly.top_cell().bbox()
    return {
        "passed": drc_count == 0 and lvs_pass,
        "drc_violations": drc_count,
        "extraction_match": lvs_pass,
        "issues": issues, "well_gap_nm": round(gap, 6),
        "bbox_nm": [round(b.width()*ly.dbu*1000,6), round(b.height()*ly.dbu*1000,6)],
        "extracted": actual.json() if actual else None,
    }
