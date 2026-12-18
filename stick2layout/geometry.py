# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Generate one mask geometry for the preview, GDSII and Virtuoso SKILL."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import tempfile

import klayout.db as db

from .project import CELL_NAME, DesignError, valid_name
from .rules import DBU_PER_GRID as D, DBU_UM, LAYERS, R

HALF_CUT = R["cut"] // 2


@dataclass
class Geometry:
    """Shared mask polygons, cell bounds and pin centres in integer GDS database units.

    A polygon has an outer loop and zero or more holes. Coordinates use the same origin as the
    solver, including any negative cell edges.
    """

    name: str
    bounds: tuple[int, int, int, int]
    masks: list[dict]
    pins: dict
    directions: dict = field(default_factory=dict)  # pin -> Virtuoso terminal direction

    def json(self):
        return {"cell": self.name, "dbu_um": DBU_UM, "bounds": self.bounds,
                "masks": self.masks, "pins": self.pins, "directions": self.directions}


def box(coords):
    """Convert a solver rectangle to KLayout database units exactly once."""
    return db.Box(*(int(v) * D for v in coords))


def make_geometry(name, solution, directions=None):
    """Merge rectangles per layer and net, then form implants around the opposite-type taps.

    Closing small metal notches can change final spacing. The engine verifies these merged masks
    before offering them for export.
    """
    groups = {}
    for shape in solution.rects:
        key = (shape["layer"], shape["net"])
        groups.setdefault(key, db.Region()).insert(box(shape["box"]))
    l, b, r, t = solution.bounds
    pw, nw = solution.well_edges
    # Implants meet where the wells meet; any gap (older layouts) is split between them.
    split = (pw + nw) // 2
    parea = box((l, split, r, t))
    narea = box((l, b, r, split))

    def tap_mask(key, within):
        x, y = solution.taps[key]
        half = R["active_width"] // 2  # the tap active itself
        out = box((x-half, y-half, x+half, y+half)) & within
        w = R["implant_width_space"] * D
        # Avoid sub-minimum implant slivers adjacent to the cutout.
        return db.Region(db.Box(
            within.left if out.left - within.left < w else out.left,
            within.bottom if out.bottom - within.bottom < w else out.bottom,
            within.right if within.right - out.right < w else out.right,
            within.top if within.top - out.top < w else out.top))
    p_tap = tap_mask("ground", narea)
    n_tap = tap_mask("power", parea)
    groups[("nimplant", "")] = (db.Region(narea) - p_tap) | n_tap
    groups[("pimplant", "")] = (db.Region(parea) - n_tap) | p_tap
    masks = []
    for (layer, net), value in groups.items():
        value = value.merged()
        if layer in ("metal1", "metal2"):
            # Fill sub-rule same-net notches before the independent GDS checks.
            radius = R[layer + "_space"] * D // 2
            value = value.sized(radius, 2).sized(-radius, 2).merged()
        for polygon in value.each():
            masks.append({
                "layer": layer, "net": net,
                "points": [(p.x, p.y) for p in polygon.each_point_hull()],
                "holes": [[(p.x, p.y) for p in polygon.each_point_hole(i)] for i in range(polygon.holes())],
            })
    pins = {k: (x*D, y*D) for k, (x, y) in solution.pins.items()}
    return Geometry(name, tuple(v*D for v in solution.bounds), masks, pins, dict(directions or {}))


def shape_polygon(shape):
    """Reconstruct the hull and its holes so an empty region stays empty during export."""
    p = db.Polygon([db.Point(x, y) for x, y in shape["points"]])
    for h in shape["holes"]:
        p.insert_hole([db.Point(x, y) for x, y in h])
    return p


def layout(geo):
    """Create one GDS top cell. Pin labels sit on Metal1 at the selected contact centres."""
    ly = db.Layout()
    ly.dbu = DBU_UM
    top = ly.create_cell(geo.name)
    for mask in geo.masks:
        top.shapes(ly.layer(LAYERS[mask["layer"]], 0)).insert(shape_polygon(mask))
    for label, (x, y) in geo.pins.items():
        top.shapes(ly.layer(LAYERS["metal1"], 0)).insert(db.Text(label, db.Trans(x, y)))
    return ly


def write_gds(geo, path):
    """Stream the mask layout without adding time-dependent GDS timestamps."""
    options = db.SaveLayoutOptions()
    options.set_format_from_filename(str(path))
    options.gds2_write_timestamps = False
    layout(geo).write(str(path), options)


def quoted(s):
    """SKILL string literal for validated names."""
    return json.dumps(s, ensure_ascii=True)


def um(value):
    """Format a database coordinate in micrometres with enough digits for half-nanometre steps."""
    # All coordinates are exact multiples of 0.0005 microns.
    return f"{value * DBU_UM:.4f}"


def xy(x, y):
    return f"list({um(x)} {um(y)})"


def skill_script(geo, library="stick2layout", cell=None, view="layout"):
    """Generate a Virtuoso procedure from the same masks used for GDS verification.

    Loading the script defines the procedure. Calling it creates a new view with a placement
    boundary, figures, terminals and labels. It refuses to overwrite an existing view.
    """
    cell = cell or geo.name
    valid_name(library, "target library")
    valid_name(view, "target view")
    if not CELL_NAME.fullmatch(cell):
        raise DesignError("The target cell must be a valid 1–31 character GDS cell name.")
    proc = f"s2lCreate_{cell}"  # named after the target, so one drawing can serve several cells
    lines = [
        f"; Generated by stick2layout from drawing {geo.name} for cell {cell}, coordinates in microns.",
        ";",
        f"; Load this file in Virtuoso, then call {proc} with the target FreePDK45 library name.",
        f"; Defaults: library {library}, cell {cell}, view {view}.",
        "; An existing view is never overwritten: delete it first or choose another view name.",
        f"procedure({proc}(@optional (libName {quoted(library)}) (cellName {quoted(cell)}) (viewName {quoted(view)}))",
        "  let((cv net term fig)",
        '    unless(ddGetObj(libName)',
        '      error("stick2layout: library %s does not exist. Create it (attached to FreePDK45) first.\\n" libName))',
        '    when(ddGetObj(libName cellName viewName)',
        '      error("stick2layout: %s/%s/%s already exists. Delete it or pass another view name.\\n" libName cellName viewName))',
        '    cv = dbOpenCellViewByType(libName cellName viewName "maskLayout" "w")',
        '    unless(cv error("stick2layout: cannot create %s/%s/%s.\\n" libName cellName viewName))',
        f"    dbCreatePRBoundary(cv list({xy(geo.bounds[0], geo.bounds[1])} {xy(geo.bounds[2], geo.bounds[1])} "
        f"{xy(geo.bounds[2], geo.bounds[3])} {xy(geo.bounds[0], geo.bounds[3])}))",
    ]
    for mask in geo.masks:
        # GDS supports holes via boundaries. SKILL needs simple figures.
        # Cut polygons with holes into rectangles for equivalent geometry.
        polygon = shape_polygon(mask)
        parts = list(db.Region(polygon).decompose_trapezoids_to_region().each()) if polygon.holes() else [polygon]
        lp = f'list({quoted(mask["layer"])} "drawing")'
        for part in parts:
            if part.is_box():
                b = part.bbox()
                lines.append(f"    dbCreateRect(cv {lp} list({xy(b.left,b.bottom)} {xy(b.right,b.top)}))")
            else:
                vertices = " ".join(xy(q.x,q.y) for q in part.each_point_hull())
                lines.append(f"    dbCreatePolygon(cv {lp} list({vertices}))")
    size = HALF_CUT * D
    for name, (x, y) in geo.pins.items():
        value = quoted(name)
        lines.extend([
            f"    net = dbMakeNet(cv {value})",
            f'    term = dbCreateTerm(net {value} {quoted(geo.directions.get(name, "inputOutput"))})',
            f'    fig = dbCreateRect(cv list("metal1" "drawing") list({xy(x-size,y-size)} {xy(x+size,y+size)}))',
            f"    dbCreatePin(net fig {value} term)",
            f'    dbCreateLabel(cv list("metal1" "drawing") {xy(x,y)} {value} "centerCenter" "R0" "stick" 0.065)',
        ])
    lines.extend([
        "    dbSave(cv)",
        "    dbClose(cv)",
        '    printf("stick2layout: created %s/%s/%s\\n" libName cellName viewName)',
        "    t", "  )", ")",
        f'printf("stick2layout: loaded. Call {proc} with your target library name.\\n")',
        ""])
    return "\n".join(lines)


def write_atomic(path, data):
    """Stage bytes or UTF-8 text beside the destination, then replace it in one rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data if isinstance(data, bytes) else data.encode("utf-8"))
            handle.close()
            # NamedTemporaryFile is 0600; give the result the mode a normal new file would get.
            mask = os.umask(0)
            os.umask(mask)
            temp.chmod(path.stat().st_mode & 0o777 if path.exists() else 0o666 & ~mask)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
