# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Normalize folded devices and match MOS graphs with fixed port names."""

from dataclasses import replace

from .project import DesignError
from .schematic import Circuit


def reduce_fingers(circuit):
    """Merge folded fingers into the devices they implement, as LVS does.

    1. Internal nodes that are interchangeable copies of each other (the middle nodes of a
       folded, mirrored series stack such as GND-B-x1-A-VOUT-A-x2-B-GND) become one node.
       They are found by colour refinement: nodes that are not ports and drive no gate or
       body, whose attached devices look the same up to the current colouring.
    2. Devices of one type with the same gate, body, length and source/drain pair merge;
       their widths add.
    Returns (reduced circuit, {reduced device name: [original device names]}).
    """
    ports = set(circuit.pins)
    devices = list(circuit.devices)
    groups = {d.name: [d.name] for d in devices}
    while True:
        changed = False
        nets = sorted({n for d in devices for n in (d.g, d.s, d.d, d.b)})
        fixed = ports | {d.g for d in devices} | {d.b for d in devices}
        palette = {}
        colour = {
            n: palette.setdefault(("fixed", n) if n in fixed else ("free",), len(palette)) for n in nets
        }
        while True:
            keys = {}
            for n in nets:
                if n in fixed:
                    keys[n] = (colour[n],)
                    continue
                attached = sorted(
                    repr((d.kind, colour[d.g], colour[d.b], colour[other], d.w, d.l))
                    for d in devices
                    for here, other in ((d.s, d.d), (d.d, d.s))
                    if here == n
                )
                keys[n] = (colour[n], tuple(attached))
            palette = {}
            refined = {n: palette.setdefault(keys[n], len(palette)) for n in nets}
            if len(set(refined.values())) == len(set(colour.values())):
                break
            colour = refined
        classes = {}
        for n in nets:
            if n not in fixed:
                classes.setdefault(colour[n], []).append(n)
        rename = {n: members[0] for members in classes.values() if len(members) > 1 for n in members[1:]}
        if rename:
            changed = True
            devices = [replace(d, s=rename.get(d.s, d.s), d=rename.get(d.d, d.d)) for d in devices]
        merged = {}
        for d in devices:
            key = (d.kind, d.g, d.b, frozenset((d.s, d.d)), d.l)
            if key in merged:
                first = merged[key]
                w = first.w + d.w if first.w is not None and d.w is not None else None
                merged[key] = replace(first, w=w)
                groups[first.name] += groups.pop(d.name)
                changed = True
            else:
                merged[key] = d
        devices = list(merged.values())
        if not changed:
            return Circuit(circuit.name, circuit.pins, devices, circuit.directions), groups


def compare(actual, expected, *, dimensions=False):
    """Match labelled ports and devices with source/drain symmetry for supported VTG MOS."""
    ap, ep = ({p.casefold(): p for p in c.pins} for c in (actual, expected))
    if set(ap) != set(ep):
        missing = [ep[p] for p in sorted(ep.keys() - ap.keys())]
        extra = [ap[p] for p in sorted(ap.keys() - ep.keys())]
        parts = ([f"no pin drawn for {', '.join(missing)}"] if missing else []) + (
            [
                f"pin {extra[0]} is not a port of the netlist"
                if len(extra) == 1
                else f"pins {', '.join(extra)} are not ports of the netlist"
            ]
            if extra
            else []
        )
        raise DesignError("Port mismatch: " + "; ".join(parts) + ".", "ports")
    for kind in ("nmos", "pmos"):
        na = sum(d.kind == kind for d in actual.devices)
        ne = sum(d.kind == kind for d in expected.devices)
        if na != ne:
            raise DesignError(
                f"Found {na} {kind.upper()} devices (parallel fingers counted once). The schematic has {ne}.",
                "count",
            )
    initial = {ap[p]: ep[p] for p in ap}
    # Try devices with the most labelled terminals first. Each known net rules
    # out candidate devices before the search has to guess internal net names.
    ordered = sorted(actual.devices, key=lambda d: (-sum(n in initial for n in d.connections()), d.name))
    expected_by_kind = {kind: [d for d in expected.devices if d.kind == kind] for kind in ("nmos", "pmos")}
    answers = {}
    calls = 0

    def search(i, mapping, reverse, used, assignment):
        nonlocal calls
        calls += 1
        if calls > 50000:
            raise DesignError(
                "Too many ambiguous matches. Name the gate ports and simplify the cell.", "ambiguous"
            )
        if i == len(ordered):
            # Symmetric devices can have several equivalent assignments. Only a
            # different W/L at a drawn position makes sizing ambiguous.
            shape = tuple((assignment[d.name].w, assignment[d.name].l) for d in ordered)
            answers[shape] = (assignment.copy(), mapping.copy())
            return dimensions or len(answers) > 1
        a = ordered[i]
        for e in expected_by_kind[a.kind]:
            if e.name in used or (dimensions and (a.w, a.l) != (e.w, e.l)):
                continue
            for bs in dict.fromkeys((e.connections(), e.connections(True))):
                # A reverse map prevents two distinct drawn nets from being
                # assigned to a single schematic net. Each branch owns its maps.
                nm, nr = mapping.copy(), reverse.copy()
                for x, y in zip(a.connections(), bs):
                    if (x in nm and nm[x] != y) or (y in nr and nr[y] != x):
                        break
                    nm[x], nr[y] = y, x
                else:
                    assignment[a.name] = e
                    if search(i + 1, nm, nr, used | {e.name}, assignment):
                        return True
                    del assignment[a.name]
        return False

    search(0, initial, {v: k for k, v in initial.items()}, set(), {})
    if not answers:
        if dimensions:
            # Distinguish a geometry size error from a true connectivity mismatch.
            matched, _ = compare(actual, expected)
            mismatches = [
                f"{d.name}: {d.w}/{d.l} nm vs {matched[d.name].w}/{matched[d.name].l} nm"
                for d in actual.devices
                if (d.w, d.l) != (matched[d.name].w, matched[d.name].l)
            ]
            raise DesignError("Extracted device W/L mismatch. " + "; ".join(mismatches), "size")
        for a in ordered:
            options = [
                e
                for e in expected_by_kind[a.kind]
                if (a.g not in initial or initial[a.g] == e.g) and (a.b not in initial or initial[a.b] == e.b)
            ]
            if not options:
                raise DesignError(
                    f"{a.kind.upper()} at {a.name} has an unexpected gate or body connection.",
                    "connectivity",
                    (a.name.rsplit(":", 1)[0],),
                )
        raise DesignError(
            "Circuit connections differ from the schematic. Check diffusion sections, contacts and vias.",
            "connectivity",
        )
    if len(answers) > 1:
        raise DesignError(
            "Multiple electrical matches imply different device sizes. Use distinct named gate nets.",
            "ambiguous",
        )
    return next(iter(answers.values()))
