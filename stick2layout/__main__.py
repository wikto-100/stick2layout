# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Command line interface shared with the desktop editor."""

import argparse
from dataclasses import fields
import json
from pathlib import Path
import re
import sys
import tempfile

from .design import DesignError, check, load_project, parse_schematic, project_schematic
from .examples import NAMES
from .project import CELL_NAME, export_paths, sibling_schematic, validate_outputs, valid_name
from .runtime import prepare


def distance(value):
    """Parse a CLI length into nanometres. The solver checks grid alignment later."""
    parsed = re.fullmatch(r"(\d+(?:\.\d+)?)(nm|um|µm)?", value, re.I)
    if not parsed:
        raise argparse.ArgumentTypeError("Use a distance like 130nm or 0.71um.")
    number, unit = parsed.groups()
    return float(number) * (1000 if unit and unit.lower() in ("um", "µm") else 1)


def make_parser():
    """Define the four commands. Unspecified solver flags stay None so JSON values survive."""
    p = argparse.ArgumentParser(
        prog="stick2layout", description="Draw, check and solve MOS-only FreePDK45 layouts."
    )
    commands = p.add_subparsers(dest="command")
    g = commands.add_parser("draw", aliases=["gui"], help="Open the Qt stick editor")
    g.add_argument("project", nargs="?", type=Path)
    source = g.add_mutually_exclusive_group()
    source.add_argument("--schematic", type=Path)
    source.add_argument("--example", choices=NAMES, help="Bundled example to open")
    g.add_argument("--top")
    c = commands.add_parser("check", help="Compare the drawn circuit with the CDL/SPICE netlist")
    c.add_argument("project", type=Path)
    c.add_argument(
        "--schematic", type=Path, help="CDL/SPICE file, overrides the schematic saved with the diagram"
    )
    c.add_argument("--top")
    c.add_argument("--json", action="store_true", help="Print circuits and device mapping as JSON")
    b = commands.add_parser(
        "build",
        help="Solve, validate, and export a layout",
        description="Writes CELL.il next to the schematic or project. Set explicit paths to "
        "write only those files, or use --all-outputs for all five files.",
    )
    b.add_argument("project", type=Path)
    b.add_argument(
        "--schematic", type=Path, help="CDL/SPICE file, overrides the schematic saved with the diagram"
    )
    b.add_argument("--top")
    b.add_argument(
        "--all-outputs", action="store_true", help="Write SKILL, GDS, JSON, KLayout report and extracted SPICE"
    )
    b.add_argument("--output", "-o", type=Path, help="Virtuoso SKILL script (.il)")
    b.add_argument("--gds", type=Path, help="GDSII geometry")
    b.add_argument("--report", type=Path, help="JSON solver, DRC and extraction results")
    b.add_argument("--drc-report", type=Path, help="KLayout report database (.lyrdb)")
    b.add_argument("--extracted", type=Path, help="Extracted SPICE")
    b.add_argument(
        "--optimize",
        action="store_true",
        default=None,
        help="Search every rail/signal layer combination (default: only the first)",
    )
    b.add_argument("--timeout", type=float, help="Total search budget in seconds (default 25)")
    b.add_argument("--constraints", type=Path, help="JSON options for height, rails and search")
    b.add_argument("--rail-layer", choices=["auto", "metal1", "metal2"])
    b.add_argument(
        "--signal-layer",
        choices=["auto", "drawn", "metal1", "metal2"],
        help="drawn: each net on the layer of its drawn route",
    )
    b.add_argument(
        "--rail-width", dest="rail_width_nm", type=distance, help="Supply rail width (default 130nm)"
    )
    b.add_argument(
        "--cell-height", dest="cell_height_nm", type=distance, help="Fixed cell height (default: minimal)"
    )
    b.add_argument(
        "--row-cell",
        action="store_true",
        default=None,
        help="Cell for abutment in rows: Metal1 rails centred on the top and bottom edges, "
        "half-spacing keep-outs at the side edges",
    )
    b.add_argument(
        "--nwell-y",
        dest="nwell_y_nm",
        type=distance,
        help="N-well bottom edge above the cell bottom; use the same value for every cell in a row",
    )
    b.add_argument("--library", default="stick2layout", help="Default Virtuoso target library")
    b.add_argument("--cell", help="Default Virtuoso target cell")
    b.add_argument("--view", default="layout", help="Default Virtuoso target view")
    b.add_argument("--quiet", action="store_true", help="Print only the result line")
    v = commands.add_parser("verify", help="Run local DRC and compare extracted MOS against CDL/SPICE")
    v.add_argument("gds", type=Path)
    v.add_argument("--schematic", type=Path, required=True)
    v.add_argument("--top")
    return p


def check_destinations(args):
    """Reject colliding outputs and protect the source files before spending time solving."""
    targets = {"output": ".il", "gds": ".gds", "report": ".json", "drc_report": ".lyrdb"}
    for name, suffix in targets.items():
        path = getattr(args, name)
        if path is not None and path.suffix.lower() != suffix:
            raise DesignError(f"--{name.replace('_', '-')} expects a {suffix} file.")
    outputs = [getattr(args, name) for name in (*targets, "extracted")]
    if not any(outputs):
        raise DesignError("Choose at least one output, for example --output cell.il.")
    validate_outputs(outputs, (args.project, args.schematic, args.constraints, sibling_schematic(args.project)))


def default_outputs(args, cell):
    """Fill paths in place. Explicit targets stand alone unless --all-outputs fills the gaps."""
    paths = export_paths((args.schematic or args.project).resolve().parent, cell)
    outputs = {"output": "skill", "gds": "gds", "report": "report", "drc_report": "drc", "extracted": "spice"}
    if args.all_outputs:
        for flag, key in outputs.items():
            if getattr(args, flag) is None:
                setattr(args, flag, paths[key])
    elif not any(getattr(args, flag) for flag in outputs):
        args.output = paths["skill"]


def build_options(args):
    """Start with Options defaults, overlay the constraints file, then apply explicit flags."""
    from .solver import Options

    keys = [field.name for field in fields(Options)]
    config = json.loads(args.constraints.read_text(encoding="utf-8")) if args.constraints else {}
    if not isinstance(config, dict) or set(config) - set(keys):
        raise DesignError("The constraints JSON accepts: " + ", ".join(keys))
    for k in keys:
        v = getattr(args, k)
        if v is not None:
            config[k] = v
    opts = Options(**config)
    opts.validate()
    return opts


def failure_summary(report):
    """One screen instead of the full JSON report (which --report still writes)."""
    from collections import Counter

    from .engine import failure_reason

    lines = [f"{report['cell']}: {report['status']} after {report.get('seconds', 0):g} s."]
    for family in report["families"]:
        issues = Counter(i["rule"] for a in family["attempts"] for i in a.get("issues", []))
        found = ", ".join(f"{rule} ×{n}" for rule, n in issues.most_common(5))
        lines.append(
            f"  {family['power_layer']} rails / {family['signal_layer']} signals: {family['status']}"
            + (f" ({found})" if found else "")
        )
    lines.append(failure_reason(report))
    return "\n".join(lines)


def input_schematic(args, project):
    """--schematic, else the schematic saved in the project, else CELL.cdl next to CELL.stick.json."""
    if args.schematic:
        return args.schematic.read_text(encoding="utf-8"), args.top
    text, _, top = project_schematic(args.project, project)
    if text:
        return text, args.top or top
    raise DesignError(
        "No schematic: pass --schematic FILE.cdl, save it into the project from the editor, "
        "or put CELL.cdl next to CELL.stick.json.",
        "schematic",
    )


def run_check(args):
    """Compare the drawing and schematic without importing Qt or starting the layout solver."""
    project = load_project(args.project)
    source, top = input_schematic(args, project)
    drawing, expected, _ = check(project, source, top)
    if args.json:
        print(
            json.dumps(
                {
                    "drawing": drawing.circuit.json(),
                    "schematic": expected.json(),
                    "device_match": {k: v.json() for k, v in drawing.dimensions.items()},
                },
                indent=2,
            )
        )
    else:
        print(
            f"{project['name']}: {len(expected.devices)} MOS devices match {expected.name} "
            f"({len(expected.pins)} ports)."
        )
    return 0


def run_verify(args):
    """Stage a copy because verify_gds writes reports beside the file it reads."""
    from .verify import verify_gds

    exp = parse_schematic(args.schematic.read_text(encoding="utf-8"), args.top)
    with tempfile.TemporaryDirectory(prefix="stick2layout-verify-") as work:
        staged = Path(work) / "input.gds"
        staged.write_bytes(args.gds.read_bytes())
        result = verify_gds(staged, exp)
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 3


def run_build(args):
    """Resolve the target cell and output paths, then export only a verified layout.

    A failed search can still write its report for diagnosis.
    """
    from .engine import solve

    p = load_project(args.project)
    source, top = input_schematic(args, p)
    args.cell = args.cell or parse_schematic(source, top).name  # the target cell follows the netlist
    if not CELL_NAME.fullmatch(args.cell):
        raise DesignError("Use a valid target cell name, e.g. --cell NAND2.")
    default_outputs(args, args.cell)
    if args.output:
        valid_name(args.library, "target library")
        valid_name(args.view, "target view")
    check_destinations(args)
    opts = build_options(args)
    result = solve(
        p,
        source,
        top,
        opts,
        (lambda s: None) if args.quiet else (lambda s: print(s, file=sys.stderr, flush=True)),
    )
    if not result.report["verified"]:
        result.export(report=args.report)
        print(failure_summary(result.report), file=sys.stderr)
        return 3
    result.export(
        skill=args.output,
        gds=args.gds,
        report=args.report,
        drc=args.drc_report,
        spice=args.extracted,
        library=args.library,
        cell=args.cell,
        view=args.view,
    )
    r = result.report
    drawn = f" (drawing {r['cell']})" if r["cell"] != args.cell else ""
    print(
        f"{args.cell}{drawn}: {r['status']} · {r['width_nm']:g} × {r['height_nm']:g} nm · "
        f"{r['area_um2']:.6g} µm² · DRC/extraction pass"
    )
    if args.output and not args.quiet:
        print(f"Wrote {args.output}.")
    return 0


def main(argv=None):
    """Dispatch the CLI or start the editor when no command is given.

    Return 0 on success, 2 for invalid input, 3 for a failed search or verification, and 4 for
    dependency, file or runtime errors. argparse exits directly for usage errors.
    """
    args = make_parser().parse_args(argv)
    try:
        if args.command in (None, "draw", "gui"):
            prepare()
            from .app import run

            return run(
                getattr(args, "project", None),
                getattr(args, "schematic", None),
                getattr(args, "top", None),
                getattr(args, "example", None),
            )
        if args.command == "check":
            return run_check(args)
        prepare()
        if args.command == "verify":
            return run_verify(args)
        return run_build(args)
    except DesignError as exc:
        print(f"{exc.code}: {exc}", file=sys.stderr)
        return 2
    except (ModuleNotFoundError, ImportError) as exc:
        print(
            f"{exc}. Start the app with ./run.sh, which installs its dependencies into .venv on first use.",
            file=sys.stderr,
        )
        return 4
    except (OSError, UnicodeError, json.JSONDecodeError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
