# Contributing to stick2layout

Start with the [inverter walkthrough](docs/development.md) to follow one cell through the code.
For placement, design rules or a failed build, see [the solver and verification guide](docs/solver.md).

## Run a cell locally

Use Python 3.11+ and run these commands from the repository root.
[run.sh](run.sh) creates an editable install in `.venv` on first use.

```sh
./run.sh --help
work=$(mktemp -d)
cp stick2layout/examples/INV.stick.json stick2layout/examples/INV.cdl "$work/"
./run.sh check "$work/INV.stick.json" --json
./run.sh build "$work/INV.stick.json" --all-outputs
./run.sh verify "$work/INV.gds" --schematic "$work/INV.cdl"
```

Look in `$work` for the SKILL script, GDS, solver report, KLayout markers and extracted SPICE.
Run `./run.sh draw "$work/INV.stick.json"` to edit the same copy.

**Try breaking it.** Choose **Erase**, click the square edge of the contact at A (the dot is the pin), then press **Ctrl+Enter**.
Metal1 still crosses poly, but the gate is open. The editor highlights `s3`. Undo and check again.
Follow the error from `extract_sticks()` to `Window.show_problem()` to see how drawing IDs become highlights.

## Where to make a change

| Change | Start here | Test |
| --- | --- | --- |
| Drawing tool or shortcut | [app.py](stick2layout/app.py) defines actions, [canvas.py](stick2layout/canvas.py) translates gestures | [test_editor.py](tests/test_editor.py) |
| Project format, save or undo | [project.py](stick2layout/project.py) validates files, [document.py](stick2layout/document.py) owns edits | [test_inputs.py](tests/test_inputs.py), [test_editor.py](tests/test_editor.py) |
| CDL or connectivity | [schematic.py](stick2layout/schematic.py), [design.py](stick2layout/design.py), [matching.py](stick2layout/matching.py) | [test_inputs.py](tests/test_inputs.py) |
| Solver setting | [Options](stick2layout/solver.py), [options_panel.py](stick2layout/options_panel.py), [CLI](stick2layout/__main__.py) | [test_commands.py](tests/test_commands.py), [test_editor.py](tests/test_editor.py) |
| Spacing or placement | [rules.py](stick2layout/rules.py), [solver.py](stick2layout/solver.py), [verify.py](stick2layout/verify.py) | [test_rules.py](tests/test_rules.py) |
| Search, GDS or SKILL | [engine.py](stick2layout/engine.py), [geometry.py](stick2layout/geometry.py) | [test_integration.py](tests/test_integration.py) |

For a new solver setting, put its default and validation in `Options`. Add the CLI argument with the same destination name.
`build_options()` reads every dataclass field from argparse. An unspecified flag must leave the constraints file's value intact.
Expose the setting in the editor and test that both entry points construct the same options.

## Run tests

```sh
# Quick checks while editing
PYTHONPATH=tests .venv/bin/python -m unittest test_inputs test_editor test_commands

# Full suite, including solver and GDS round trips
.venv/bin/python -m unittest discover -s tests -v

# Exercise drawing, undo, generation and the SKILL save dialog without a display
QT_QPA_PLATFORM=offscreen PYTHONPATH=. .venv/bin/python tests/desktop_smoke.py "$(mktemp -d)"
```

If you have FreePDK45, set `PDK_DIR` to the directory containing `ncsu_basekit` before running the suite.
Two tests compare the layer numbers and rule values to the installed Calibre deck. They skip without the kit.
For physical rule changes, also run the [Calibre checks](docs/solver.md#check-a-rule-change).

## Sending a change

Contributions to stick2layout use [GPL v3](LICENSE). Keep upstream licenses and notices with any third-party code you add.

Include a small case that reproduces the problem and a test for the expected behaviour.
For solver changes, include the routing options, timeout and verification result. Different valid placements can have the same area.
For editor changes, describe the clicks or shortcuts so someone else can reproduce them.
