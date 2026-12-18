# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Check public command behavior and preservation of input files."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

from stick2layout.__main__ import main, build_options, make_parser
from stick2layout.engine import Build
from stick2layout.examples import example
from stick2layout.design import DesignError, load_project


class Commands(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.diagram = self.root / "INV.stick.json"
        self.cdl = self.root / "INV.cdl"
        self.data, self.source = example("INV")
        self.diagram.write_text(json.dumps(self.data))
        self.cdl.write_text(self.source)

    def invoke(self, command, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = main([command, str(self.diagram), *map(str, args)])
        return status, out.getvalue(), err.getvalue()

    def test_check_json(self):
        status, out, err = self.invoke("check", "--json")
        self.assertEqual(status, 0, err)
        data = json.loads(out)
        self.assertEqual(data["schematic"]["name"], "INV")
        self.assertEqual(len(data["device_match"]), 2)

    def test_explicit_over_embedded_over_sibling(self):
        self.data["schematic"] = {"text": self.source, "top": "INV"}
        self.diagram.write_text(json.dumps(self.data))
        self.cdl.write_text("invalid")
        self.assertEqual(self.invoke("check")[0], 0)
        self.assertEqual(self.invoke("check", "--schematic", self.cdl)[0], 2)

    def test_missing_netlist(self):
        self.cdl.unlink()
        status, _, err = self.invoke("check")
        self.assertEqual(status, 2)
        self.assertIn("No schematic", err)

    def test_unreadable_project(self):
        self.diagram.write_text("{")
        with self.assertRaises(DesignError):
            load_project(self.diagram)

    def test_invalid_export_paths_rejected_before_solving(self):
        for args in (
            ("--extracted", self.cdl),
            ("--report", self.diagram),
            ("--gds", self.root / "out.txt"),
            ("--cell", "../outside"),
            ("--report", self.root / "out.json", "--extracted", self.root / "out.json"),
        ):
            with self.subTest(args=args), patch("stick2layout.engine.solve") as solve:
                solve.side_effect = AssertionError("invalid output reached solver")
                self.assertEqual(self.invoke("build", *args)[0], 2)
        self.assertEqual(self.cdl.read_text(), self.source)

    def test_constraints_override(self):
        path = self.root / "limits.json"
        path.write_text(json.dumps({"timeout": 10, "rail_layer": "metal2", "optimize": True}))
        args = make_parser().parse_args(
            [
                "build",
                str(self.diagram),
                "--constraints",
                str(path),
                "--timeout",
                "5",
                "--rail-width",
                "0.13um",
            ]
        )
        opts = build_options(args)
        self.assertEqual((opts.timeout, opts.rail_width_nm, opts.rail_layer), (5, 130, "metal2"))
        self.assertTrue(opts.optimize)

    def test_all_outputs_respects_custom_paths(self):
        from stick2layout.__main__ import default_outputs

        script = self.root / "custom.il"
        args = make_parser().parse_args(["build", str(self.diagram), "--all-outputs", "-o", str(script)])
        default_outputs(args, "INV")
        self.assertEqual(args.output, script)
        self.assertEqual(args.gds, self.root / "INV.gds")

    def test_bad_constraint_types(self):
        path = self.root / "limits.json"
        for value in ([], {"time": 2}, {"timeout": True}, {"optimize": 1}, {"rail_width_nm": None}):
            with self.subTest(value=value):
                path.write_text(json.dumps(value))
                self.assertEqual(self.invoke("build", "--constraints", path)[0], 2)

    def test_infeasible_writes_only_report(self):
        report = self.root / "failed.json"
        gds = self.root / "cell.gds"
        gds.write_bytes(b"existing")
        status, _, err = self.invoke("build", "--cell-height", "200nm", "--report", report, "--gds", gds)
        self.assertEqual(status, 3, err)
        self.assertEqual(json.loads(report.read_text())["status"], "INFEASIBLE")
        self.assertEqual(gds.read_bytes(), b"existing")

    def test_export_cannot_overwrite_another_artifact(self):
        dest = self.root / "out"
        build = Build({"verified": True}, geometry=object(), gds=b"gds")
        with self.assertRaises(ValueError):
            build.export(report=dest, gds=dest)
        self.assertFalse(dest.exists())

    def test_export_validates_all_paths_before_writing(self):
        report = self.root / "data.json"
        report.write_text("existing")
        build = Build({"verified": True}, geometry=object(), gds=b"gds")
        with self.assertRaises((ValueError, OSError)):
            build.export(report=report, gds=self.root)
        self.assertEqual(report.read_text(), "existing")

    def test_script_only_output(self):
        script = self.root / "layout.il"
        status, out, err = self.invoke("build", "-o", script)
        self.assertEqual(status, 0, err)
        self.assertEqual(set(self.root.iterdir()), {self.diagram, self.cdl, script})
        self.assertIn("procedure(s2lCreate_INV", script.read_text())
        self.assertNotIn("s2lCreate_", out)
        self.assertNotIn("load(", out)
