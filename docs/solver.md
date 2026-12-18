# Placement and verification

[Model](../stick2layout/solver.py) describes where shapes may go. [Search](../stick2layout/engine.py) asks OR-Tools CP-SAT for coordinates, then checks the result with KLayout.
**A solver candidate can still fail verification.** The solver sees individual rectangles. The checker sees the merged polygons written to GDS.

## Keep the units straight

| Where | Unit | Example for a 50 nm channel |
| --- | --- | --- |
| Drawing | Integer points, no physical scale | Gate position only |
| CDL and `Device` | SPICE length converted to decimal nm | `50n` → 50 nm |
| `Model` and `LayoutSolution` | 2.5 nm per integer step | 20 steps |
| `Geometry` and generated GDS | 0.5 nm per database unit | 100 units |
| SKILL | Micrometres | 0.0500 µm |

[rules.py](../stick2layout/rules.py) holds `RULES_NM` in nm and `R` in solver steps.
Use `grid()` at the model boundary. It rejects off-grid values.
`geometry.box()` multiplies by five for KLayout. Area bounds are in **squared** steps until `area_um2()` converts them.

## Read the model in this order

1. **Choose routing.** A family is one rail layer and one signal policy. Standard starts with 130 nm Metal2 rails and signals on their drawn layers. A mixed signal uses Metal2. The default minimises area in one family. `--optimize` or **Try all routing combinations** searches the allowed alternatives, skipping equivalent choices.
2. **Place transistors.** `Model.build()` anchors the lower left of the NMOS active at the origin. Each vertical poly column has width L. Active height at the crossing sets W. `diffusion_row()` steps the active edge between unlike widths and leaves gaps at drawn breaks.
3. **Place contacts.** Each cut stays on its assigned diffusion piece or poly. A local poly extension fits the gate contact without changing L. The model adds a tap in each well to tie the body to the correct supply.
4. **Route.** `_route_metals()` connects supplies vertically to the rails. `connect_signal()` gives a multi-contact signal a horizontal track per contact group and joins tracks with a vertical wire. The solver can move these wires while preserving the drawn connections.
5. **Constrain edges.** Standalone cells contain the rails. Row cells centre Metal1 rails on their top and bottom edges. The Nangate preset uses 1400 nm height, 170 nm rails and an N-well edge 590 nm above the bottom. Its GDS bounding box is 1570 nm high because the rails extend past the placement boundary.

## What counts as a result

`Search.run()` minimises boundary width × height. For each candidate, `Search.verify()` does four things.

1. [make_geometry()](../stick2layout/geometry.py) merges rectangles by layer and net, creates implants and closes small same-net metal notches.
2. [verify_gds()](../stick2layout/verify.py) runs the [bundled rule deck](../stick2layout/deck/NOTICE.txt) and supplemental checks on the written GDS.
3. `extract()` identifies gates from poly crossing active, connects layers through cuts and follows taps to the wells. The matcher compares the recovered circuit to the schematic, including W/L.
4. The engine checks the exported bounds, accounting for shared rails. A failure excludes that placement. A pass sets the area to beat.

The engine shares time across families and revisits unfinished searches. Before the first verified layout, a family may use more than its share to reach a candidate.
With a verified layout, `Search.polish()` fixes its area and tries to reduce weighted wire length.
The timeout budgets the area search. Verification and wire shortening can add wall time.

## Diagnose a failed build

Request a report with `--report /tmp/cell.report.json` or use `--all-outputs`.
Start with the top-level `verified` and `status`, then inspect `families[].attempts[].issues`.
The KLayout `.lyrdb` file contains deck markers. The JSON also includes supplemental, connectivity and bounds failures.

| Status | Meaning |
| --- | --- |
| `OPTIMAL` | The lower bound rules out a smaller layout for the routing choices searched. |
| `FEASIBLE` | The layout passed verification. A smaller one may exist. |
| `INFEASIBLE` | The model ruled out placement under these constraints. Check fixed height and routing first. |
| `NO_VERIFIED_LAYOUT` | Search ended without a passing candidate. Check for rejected geometry or a timeout. |
| `CANCELLED` | Search stopped before a verified layout was retained. |

An individual attempt can say `FEASIBLE` and still have `verified: false`.
If cancellation happens after a verified candidate, the engine can return that layout with `cancelled: true`.

## Check a rule change

Compare the rule against the installed FreePDK45 deck. Test the exact boundary and one 2.5 nm step on either side in [test_rules.py](../tests/test_rules.py).
Two cases are easy to misread.

- Wells may touch. Separated wells need a 225 nm gap. Keep active at least 55 nm from the opposite well even where a merged-well check would pass.
- Metal1.5 and Metal2.5 require both facing edges to qualify. In the Calibre test pattern a 130 nm rail with a 70 nm gap passed against 65 and 90 nm wires and failed against 95 and 130 nm wires. Merged same-net wires can create wide edges, so check the final polygons too.

For final DRC and layout-versus-schematic (LVS) confirmation, use a host with Calibre and `PDK_DIR` configured.
Put each GDS beside its matching CDL. The filename stem, GDS top and schematic cell must agree.

```sh
bash tests/calibre.sh INV.gds NAND2.gds NOR2.gds
```

[calibre.sh](../tests/calibre.sh) prints a fresh report directory for each cell and stops at the first DRC error or LVS mismatch.

[Inverter walkthrough](development.md) · [Contributing and tests](../CONTRIBUTING.md)
