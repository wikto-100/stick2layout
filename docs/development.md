# How a drawing becomes a layout

Follow the bundled [INV drawing](../stick2layout/examples/INV.stick.json) and [its CDL](../stick2layout/examples/INV.cdl).
The editor and CLI meet in two functions. **Check** calls `design.check()`. **Generate** and **build** call `engine.solve()`, which runs that same check once before placement.

```text
.stick.json → extract_sticks() → drawn circuit ─┐
                                               ├─ check() → sized drawing
.cdl        → parse_schematic() → reference ────┘

sized drawing → Model → candidate rectangles → merged masks → GDS
GDS → DRC + extraction → verified Build → preview and SKILL
```

## 1. Read the inputs

[project.py](../stick2layout/project.py) validates version 1 JSON. Drawing coordinates are integer grid points from −200 to 200.
They describe connectivity and order. Channel length comes from the CDL regardless of where you draw the gate.

| Field | Meaning |
| --- | --- |
| `name`, `supplies` | Drawing name and the port names for power and ground |
| `sticks` | Horizontal or vertical segments with `layer`, `a` and `b` |
| `cuts` | A `contact` or `via1` at a point, stored as `kind` and `at` |
| `pins` | A port `name` at a point on a metal `layer` |
| `schematic` | Optional embedded `text`, source `name` and selected `top` |

Every stick, cut and pin has a unique `id`. The editor uses it for selection, editing and error highlights.
The netlist comes from `--schematic`, then the embedded copy, then a matching file beside the project, in that order.

[schematic.py](../stick2layout/schematic.py) indexes the subcircuits and parses only the chosen body.
On a MOS line, terminals appear in **drain, gate, source, bulk** order. The `Device` constructor takes **gate, source, drain, bulk**.
For example, `Mn1 Y A GND GND nmos_vtg W=90n L=50n` connects the gate to A and both source and body to GND.

## 2. Trace the inverter

Open [extract_sticks()](../stick2layout/design.py) alongside the JSON.

- Poly stick `s3` crosses the NMOS row at (4, 0) and the PMOS row at (4, 8). Each crossing creates a transistor and splits that diffusion row into left and right sections.
- Contact `c1` at (4, 4) connects Metal1 to the shared gate. Pin `p1` names that component A.
- On the left, `c2` and `c5` connect diffusion to Metal1. Vias `c3` and `c6` reach the Metal2 route labeled Y. The right sections connect to GND and VDD.

The code joins points on the same conductor using `Union`. Cuts join layers.
A pin names a connected component. Giving two separate components the same name raises an open-circuit error.

The returned `Drawing` also records physical choices that a circuit graph alone would lose.
A **landing** says which section or gate a contact must touch. A **strap** joins gate columns with horizontal poly.
A **break** splits a diffusion section into two separate pieces. Those pieces can still connect through metal.

## 3. Assign transistor sizes

Run this from the repository root after `./run.sh --help`.

```sh
.venv/bin/python - <<'PY'
from stick2layout.design import check
from stick2layout.examples import example

drawing, schematic, nets = check(*example("INV"))
for key, device in drawing.dimensions.items():
    print(key, device.name, f"W={device.w:f} nm, L={device.l:f} nm")
PY
```

| Drawn device | CDL device | W | L |
| --- | --- | --- | --- |
| `s3:nmos` | Mn1 | 90 nm | 50 nm |
| `s3:pmos` | Mp1 | 145 nm | 50 nm |

[matching.py](../stick2layout/matching.py) fixes the ports by name and tries both source/drain orientations.
Internal nets can have different names. The returned `nets` map records their correspondence.
If two valid matches assign different sizes to the same drawn device, checking stops with an ambiguity error.

For folded devices, `reduce_fingers()` groups parallel devices and tracks the original IDs.
`check()` divides the matched total width evenly among the drawn fingers.
A 180 nm NMOS drawn twice gets 90 nm per finger. Both devices on a straight poly column must share L.

## 4. Generate and export

[The solver](solver.md) chooses physical coordinates and routes. [geometry.py](../stick2layout/geometry.py) builds polygons.
[verify.py](../stick2layout/verify.py) reads the GDS back, checks spacing and other rules, then compares the extracted devices with the CDL, including W and L.

The drawn Y pin identifies the net on Metal2. In the generated layout the solver picks a contact on that net as the label site.
Every contact lands on Metal1, so GDS labels and SKILL pins can consistently use Metal1.
Supply labels use the body taps.

The GDS top follows the drawing name. The SKILL target normally follows the selected subcircuit.
The CLI can override it with `--cell`. Changing the script filename alone leaves the procedure name unchanged.

## How the editor keeps state

With no command, [the CLI](../stick2layout/__main__.py) starts Qt. [runtime.py](../stick2layout/runtime.py) checks for the layout dependencies and [theme.py](../stick2layout/theme.py) applies the desktop colours.

[Window](../stick2layout/app.py) connects [Canvas](../stick2layout/canvas.py) signals to edits.
For a new drawing operation, validate the gesture, call `document.stash()` just before the mutation, then call `changed()` once.
This marks the file dirty and disables stale exports. Changing a solver setting only calls `invalidate()`.
Hiding a layer affects the view and pin picking. The checker still sees the entire drawing.

[Document](../stick2layout/document.py) stores geometry and supply overrides in undo history.
[NetlistPanel](../stick2layout/netlist_panel.py) owns the live text and cell selection. The embedded text can be older until save.
[OptionsPanel](../stick2layout/options_panel.py) builds the same `Options` used by the CLI.

Generation passes a copy of the project and current netlist to `Worker`.
The worker sends progress, errors and results back to the window. Stop sets a cancellation event.
Closing during generation waits for the thread to finish before asking about unsaved edits.

[Contributing and tests](../CONTRIBUTING.md) · [Solver and verification](solver.md)
