# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Search routing choices and retain layouts that pass independently."""
from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
import threading
import time

from ortools.sat.python import cp_model

from .design import check, pin_directions
from .geometry import Geometry, make_geometry, skill_script, write_atomic, write_gds
from .project import validate_outputs
from .rules import DBU_PER_GRID, GRID_NM, PROFILE, grid, nm
from .solver import Model, Options
from .verify import verify_gds

# CP-SAT's feasibility-jump and LNS workers only join from about 8 workers on.
WORKERS = max(4, min(12, os.cpu_count() or 4))
ATTEMPTS = 5  # candidates per family and pass that may fail verification before the family is given up
POLISH_SECONDS = (2, 5)  # wire tidy-up after the search: at least, and at most, this long


def area_um2(val):
    """Convert an area in squared solver steps to µm². An unknown bound stays unknown."""
    return round(val * float(GRID_NM)**2 / 1e6, 12) if val is not None else None


@dataclass
class Build:
    """Search report and, on success, the verified artifacts kept after temporary files vanish."""

    report: dict
    geometry: Geometry | None = None
    gds: bytes | None = None
    rdb: bytes | None = None
    spice: str | None = None

    def export(self, *, skill=None, gds=None, report=None, drc=None, spice=None, library="stick2layout",
               cell=None, view="layout"):
        """Write only the requested files, validating all destinations before the first write.

        Each replacement is atomic. The set of files is not a single transaction. A report can be
        saved even if the search found no verified geometry.
        """
        if (skill or gds or drc or spice) and self.geometry is None:
            raise ValueError("This run has no verified geometry to export.")
        validate_outputs((skill, gds, report, drc, spice))
        produced = {}
        if report:
            produced[Path(report)] = json.dumps(self.report, indent=2) + "\n"
        if gds:
            produced[Path(gds)] = self.gds
        if drc:
            produced[Path(drc)] = self.rdb
        if spice:
            produced[Path(spice)] = self.spice
        if skill:  # the target cell defaults to the netlist's subcircuit, not the drawing's name
            cell = cell or self.report.get("schematic_subcircuit")
            produced[Path(skill)] = skill_script(self.geometry, library, cell, view)
        for path, data in produced.items():
            write_atomic(path, data)


def failure_reason(report):
    """Explain a failed search in both the editor and the command line."""
    if report["status"] == "INFEASIBLE":
        return "No placement fits. Try Auto for cell height and routing layers."
    if report["status"] == "CANCELLED":
        return "Stopped before any layout passed verification."
    for family in reversed(report["families"]):
        for attempt in reversed(family["attempts"]):
            if issues := attempt.get("issues"):
                issue = issues[-1]
                return f"Last rejected candidate: {issue['rule']}: {issue['message']}"
    return "Nothing passed within the time limit. Increase the time limit and try again."


def distinct_families(families, project, drawing):
    """Drop "drawn" when it equals an all-Metal1 or all-Metal2 search: every routed signal net
    (two or more contacts, not a supply) was drawn on that one layer."""
    supplies = {n.casefold() for n in project["supplies"].values()}
    landed = Counter(c.net for c in drawing.landings if c.net.casefold() not in supplies)
    drawn = {drawing.net_layers.get(n, "metal1") for n, k in landed.items() if k > 1}
    if len(drawn) > 1:
        return families
    same = drawn.pop() if drawn else "metal1"
    return [f for f in families if f[1] != "drawn" or (f[0], same) not in families] or families


def describe(power, signals):
    label = "signals on their drawn layers" if signals == "drawn" else \
        f"{signals.replace('metal', 'Metal')} signal routing"
    return f"{power.replace('metal', 'Metal')} rails and {label}"


class FirstSolution(cp_model.CpSolverSolutionCallback):
    """Signal the deadline watcher as soon as CP-SAT has a candidate, before GDS checks."""

    def __init__(self):
        super().__init__()
        self.found = threading.Event()

    def on_solution_callback(self):
        self.found.set()


def run_solver(model, until, limit, cancelled):
    """Solve until `until`; if there is no solution by then, go on until the first one or `limit`."""
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(0.01, limit - time.monotonic())
    solver.parameters.num_search_workers = WORKERS
    solver.parameters.random_seed = 7
    first = FirstSolution()
    finished = threading.Event()

    def watch():
        while not finished.wait(0.10):
            if cancelled.is_set() or (first.found.is_set() and time.monotonic() >= until):
                solver.stop_search()
                return

    waiter = threading.Thread(target=watch, daemon=True)
    waiter.start()
    try:
        status = solver.solve(model, first)
    finally:
        finished.set()
        waiter.join()
    return solver, status


class Search:
    """Best verified layout over the routing families, sharing one incumbent."""

    def __init__(self, project, expected, options, report, folder, progress, cancelled, limit):
        self.project, self.expected, self.options, self.limit = project, expected, options, limit
        self.report, self.folder, self.progress, self.cancelled = report, folder, progress, cancelled
        self.directions = pin_directions(expected, project["supplies"].values())
        self.best, self.best_area = None, None
        self.winner = None  # (form, its variable values, metal length) of the verified incumbent

    def run(self, index, form, family, until):
        """Solve one family until `until`, verifying each candidate. Returns when the family is
        proven, out of time, or has had ATTEMPTS candidates rejected. While nothing is verified
        yet, the family may run past `until` (up to the total limit) to reach a first layout."""
        if self.best_area is not None:  # only a smaller layout can improve the result
            form.m.add(form.area < self.best_area)
        for _ in range(ATTEMPTS):
            hard = self.limit if self.best is None else until
            if hard - time.monotonic() <= 0 or self.cancelled.is_set():
                return
            solver, status = run_solver(form.m, until, hard, self.cancelled)
            family["status"] = solver.status_name(status)
            log = {"status": family["status"], "seconds": round(solver.wall_time, 3), "branches": solver.num_branches}
            family["attempts"].append(log)
            if status == cp_model.INFEASIBLE:
                # Under "area < best" this proves best is a bound; without an incumbent the family is empty.
                self.raise_bound(family, self.best_area)
                return
            if solver.best_objective_bound >= 1:
                self.raise_bound(family, int(solver.best_objective_bound))
            if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                return
            if self.verify(f"candidate_{index}_{len(family['attempts'])}", form, solver, log):
                self.progress(f"Verified {self.report['width_nm']:g} × {self.report['height_nm']:g} nm "
                              f"({self.report['area_um2']:.6g} µm²)")
                return
            # A rectangle solution can fail a merged-polygon or connectivity check.
            # Remove that placement and let the solver search another candidate.
            family["status"] = "DRC_REJECTED"
            form.exclude(solver)

    @staticmethod
    def raise_bound(family, bound):
        """Retain the strongest area lower bound proved for this routing choice across attempts."""
        if bound is not None:
            family["lower_bound_grid2"] = max(bound, family["lower_bound_grid2"] or 0)

    def polish(self, until):
        """Re-solve the winning family with its area fixed, for the shortest metal. Keeps the
        searched layout unless a shorter one is found and verified by `until`."""
        form, values, before = self.winner
        m = form.m
        m.add(form.area == self.best_area)
        m.minimize(form.wire)
        m.clear_hints()
        for var, value in zip(form.vars, values):
            m.add_hint(var, value)
        # Weighted wire length (Model.wire) before and after.
        log = self.report["polish"] = {"wire_before_nm": nm(before), "wire_after_nm": nm(before),
                                       "attempts": []}
        for k in range(2):
            if until - time.monotonic() <= 0 or self.cancelled.is_set():
                return
            solver, status = run_solver(m, until, until, self.cancelled)
            attempt = {"status": solver.status_name(status), "seconds": round(solver.wall_time, 3)}
            log["attempts"].append(attempt)
            if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE) or solver.objective_value >= before:
                return
            if self.verify(f"polish_{k}", form, solver, attempt):
                log["wire_after_nm"] = nm(self.winner[2])
                return
            form.exclude(solver)

    def verify(self, name, form, solver, log):
        """Rebuild and read back a candidate before updating the best verified solution.

        The report records rejected attempts too. Only a passing candidate replaces the stored
        masks, GDS, rule report and extracted netlist.
        """
        result = form.result(solver)
        candidate = make_geometry(self.project["name"], result, self.directions)
        gds = self.folder / f"{name}.gds"
        write_gds(candidate, gds)
        rails = [(r["layer"], [v * DBU_PER_GRID for v in r["box"]]) for r in result.rects if r["rail"]]
        verification = verify_gds(gds, self.expected, rails)
        x0, y0, x1, y1 = result.bounds
        w, h = nm(x1 - x0), nm(y1 - y0)
        # Edge rails stick out by half their width above and below the cell boundary.
        overhang = nm(grid(self.options.rail_width_nm)) if self.options.row_cell else 0
        if verification["bbox_nm"] != [w, h + overhang]:
            verification["passed"] = False
            verification["issues"].append({"rule": "BOUNDS", "message": "Exported area differs from the solver area."})
        log.update({"area_um2": area_um2(result.area), "verified": verification["passed"],
                    "issues": verification["issues"]})
        if not verification["passed"]:
            return False
        self.best_area = result.area
        self.winner = (form, [solver.value(v) for v in form.vars], int(solver.value(form.wire)))
        self.report.update({
            "area_um2": area_um2(result.area), "width_nm": w, "height_nm": h,
            "verified": True, "power_layer": form.power_layer, "signal_layer": form.signal_layer,
            "rail_width_nm": self.options.rail_width_nm, "verification": verification,
            "row_cell": self.options.row_cell, "nwell_y_nm": nm(result.well_edges[1] - y0),
        })
        self.best = Build(self.report, candidate, gds.read_bytes(), gds.with_suffix(".lyrdb").read_bytes(),
                          gds.with_suffix(".extracted.spice").read_text())
        return True


def solve(project, schematic_text, top=None, options=None, progress=lambda s: None, cancelled=None):
    """Check, place and verify a single cell, returning a Build.

    Invalid input raises DesignError. A valid search can finish without a layout, so callers must
    inspect report['verified']. Cancellation can still return a verified result found earlier.
    """
    options = options or Options()
    cancelled = cancelled or threading.Event()
    families = options.families()
    started = time.monotonic()
    limit = started + options.timeout
    drawing, expected, nets = check(project, schematic_text, top)
    families = distinct_families(families, project, drawing)
    dims = drawing.dimensions
    report = {
        "cell": project["name"], "schematic_subcircuit": expected.name, "rules": PROFILE,
        "grid_nm": float(GRID_NM),
        "devices": [{"stick": d.name, "schematic": dims[d.name].name, "w_nm": float(dims[d.name].w),
                     "l_nm": float(dims[d.name].l), "fingers": dims[d.name].fingers}
                    for d in drawing.circuit.devices],
        "families": [], "area_um2": None, "lower_bound_um2": None, "verified": False,
        "scope": "Two aligned CMOS rows (diffusion breaks and poly straps as drawn) with automatic in-cell taps; each signal net is routed on one layer.",
    }

    def share(left):
        """Deadline for the next of `left` families: an equal part of the remaining time."""
        now = time.monotonic()
        return now + (limit - now) / left

    stopped = lambda: time.monotonic() >= limit or cancelled.is_set()
    with tempfile.TemporaryDirectory(prefix="stick2layout-") as directory:
        search = Search(project, expected, options, report, Path(directory), progress, cancelled, limit)
        forms = []
        # Pass 1: each family gets its share; time a family leaves unused rolls over to the next.
        for i, (power, signals) in enumerate(families):
            if stopped():
                break
            progress(f"Searching {describe(power, signals)}")
            form = Model(drawing, expected, nets, options, power, signals)
            family = {"power_layer": power, "signal_layer": signals, "attempts": [],
                      "lower_bound_grid2": None, "status": "UNKNOWN"}
            report["families"].append(family)
            forms.append((i, form, family))
            search.run(i, form, family, share(len(families) - i))
        # Pass 2: families their share cut short continue with the time the others left over.
        unfinished = [f for f in forms if f[2]["status"] in ("FEASIBLE", "UNKNOWN")]
        for k, (i, form, family) in enumerate(unfinished):
            if stopped():
                break
            progress(f"Continuing {describe(family['power_layer'], family['signal_layer'])}")
            search.run(i, form, family, share(len(unfinished) - k))
        if search.best is not None and not cancelled.is_set():
            progress("Shortening wires")
            low, high = POLISH_SECONDS
            now = time.monotonic()
            search.polish(now + min(high, max(low, limit - now)))

    best, best_area = search.best, search.best_area
    complete = len(report["families"]) == len(families)
    # A family proven empty without an incumbent (INFEASIBLE, no bound) cannot hold a smaller layout.
    relevant = [f for f in report["families"] if f["status"] != "INFEASIBLE" or f["lower_bound_grid2"] is not None]
    # The cheapest family sets the global bound. An untried family or an
    # unknown bound leaves open the possibility of a smaller cell.
    bounds = [f["lower_bound_grid2"] for f in relevant]
    lower = min(bounds) if complete and bounds and None not in bounds else None
    report["lower_bound_um2"] = area_um2(lower)
    report["seconds"] = round(time.monotonic() - started, 3)
    if best is not None:
        # OPTIMAL: no modeled family can hold a placement smaller than the verified incumbent.
        proven = lower is not None and lower >= best_area and not cancelled.is_set()
        report["status"] = "OPTIMAL" if proven else "FEASIBLE"
        if lower is not None:
            report["lower_bound_um2"] = area_um2(min(lower, best_area))
        report["cancelled"] = cancelled.is_set()
        return best
    if cancelled.is_set():
        report["status"] = "CANCELLED"
    elif complete and all(f["status"] == "INFEASIBLE" for f in report["families"]):
        report["status"] = "INFEASIBLE"
    else:
        report["status"] = "NO_VERIFIED_LAYOUT"
    return Build(report)
