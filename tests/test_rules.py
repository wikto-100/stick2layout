# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Geometry at FreePDK45 boundaries, in 0.5 nm database units."""

import os
from pathlib import Path
import re
import tempfile
import threading
import unittest

import klayout.db as db
from ortools.sat.python import cp_model

from stick2layout.deck import FreePDK45_drc as freepdk
from stick2layout.deck.klayout_drc import Deck
from stick2layout.design import DesignError
from stick2layout.engine import solve
from stick2layout.examples import example
from stick2layout.rules import DBU_UM, LAYERS, RULES_NM, grid, nm
from stick2layout.solver import Model, Options, Rect
from stick2layout.verify import supplemental


class SolverTests(unittest.TestCase):
    def test_grid_round_trip(self):
        for steps in range(-80, 81):
            self.assertEqual(grid(nm(steps)), steps)
        for value in (1, 51, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(DesignError):
                grid(value)

    def test_layer_combinations(self):
        self.assertEqual(len(Options(optimize=True).families()), 6)
        self.assertEqual(Options().families(), [("metal2", "drawn")])
        self.assertEqual(Options(rail_width_nm=65).families(), [("metal1", "drawn")])
        self.assertEqual(Options(row_cell=True).families(), [("metal1", "drawn")])

    def test_invalid_options(self):
        for options in (
            dict(rail_layer="metal2", row_cell=True),
            dict(rail_width_nm=62.5),
            dict(rail_width_nm=67.5, rail_layer="metal2"),
            dict(cell_height_nm=501),
            dict(cell_height_nm=600, nwell_y_nm=600),
            dict(timeout=0),
            dict(timeout=601),
            dict(signal_layer="metal4"),
        ):
            with self.subTest(options=options), self.assertRaises(DesignError):
                Options(**options).validate()

    def test_cancel_before_search(self):
        stop = threading.Event()
        stop.set()
        result = solve(*example("INV"), cancelled=stop)
        self.assertEqual(result.report["status"], "CANCELLED")
        self.assertFalse(result.report["verified"])
        self.assertIsNone(result.gds)

    def test_exact_diagonal_spacing(self):
        # 15² + 20² = 25². A bounding-box approximation would reject the diagonal.
        for dx, dy in [(15, 19), (15, 20), (15, 21), (24, 0), (25, 0), (26, 0)]:
            with self.subTest(dx=dx, dy=dy):
                model = Model.__new__(Model)
                model.m = cp_model.CpModel()
                model.uid = 0
                model.separated(Rect("metal1", -10, -10, 0, 0), Rect("metal1", dx, dy, dx + 10, dy + 10), 25)
                solver = cp_model.CpSolver()
                solver.parameters.num_search_workers = 1
                self.assertEqual(
                    solver.solve(model.m),
                    cp_model.OPTIMAL if dx * dx + dy * dy >= 625 else cp_model.INFEASIBLE,
                )


class GeometryTests(unittest.TestCase):
    def setUp(self):
        self.layout = db.Layout()
        self.layout.dbu = DBU_UM
        self.top = self.layout.create_cell("Boundary")

    def box(self, layer, *coords):
        self.top.shapes(self.layout.layer(LAYERS[layer], 0)).insert(db.Box(*coords))

    def test_wide_edge_qualification(self):
        # 130 nm lower wire, 70 nm gap. Only upper widths >90 nm with length >=300 nm qualify.
        for layer in ("metal1", "metal2"):
            for i, (width, length) in enumerate([(180, 1000), (185, 595), (185, 600), (260, 1000)]):
                x = i * 2000
                self.box(layer, x, 0, x + 1000, 260)
                self.box(layer, x, 400, x + length, 400 + width)
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "bounds.gds"
            self.layout.write(str(path))
            deck = Deck(
                str(path),
                str(path.with_suffix(".lyrdb")),
                freepdk.DESCRIPTION,
                mode=freepdk.MODE,
                threads=1,
                quiet=True,
            )
            freepdk.drc(deck)
            rules = [deck.rdb.category_by_id(item.category_id()).name() for item in deck.rdb.each_item()]
            for rule in ("METAL1.5", "METAL2.5"):
                self.assertEqual(rules.count(rule), 2, rules)
            issues, _ = supplemental(self.layout, [("metal1", [0, 0, 1000, 260])])
            self.assertNotIn("WIDE.METAL", [i["rule"] for i in issues])

    def test_opposite_enclosure(self):
        self.box("contact", 0, 0, 130, 130)
        self.box("active", -10, -10, 140, 140)
        for enclosure in (65, 70, 75):
            for vertical in (True, False):
                with self.subTest(enclosure=enclosure, vertical=vertical):
                    self.top.shapes(self.layout.layer(11, 0)).clear()
                    x, y = (0, enclosure) if vertical else (enclosure, 0)
                    self.box("metal1", -x, -y, 130 + x, 130 + y)
                    issues, _ = supplemental(self.layout, [])
                    self.assertEqual(any(i["rule"] == "METAL1.3" for i in issues), enclosure < 70)

    def test_separate_and_touching_wells(self):
        self.box("pwell", 0, 0, 1000, 500)
        for gap in (0, 445, 450, 455):
            with self.subTest(gap=gap):
                self.top.shapes(self.layout.layer(3, 0)).clear()
                self.box("nwell", 0, 500 + gap, 1000, 1500)
                issues, _ = supplemental(self.layout, [])
                self.assertEqual(any(i["rule"] == "WELL.2" for i in issues), 0 < gap < 450)


@unittest.skipUnless(os.getenv("PDK_DIR"), "Set PDK_DIR to compare against the installed FreePDK45 deck")
class InstalledKit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = Path(os.environ["PDK_DIR"]) / "ncsu_basekit/techfile/calibre"
        cls.deck = (folder / "calibreDRC.rul").read_text()

    def test_layer_numbers(self):
        layers = dict(re.findall(r"^layer (\w+) +(\d+)", self.deck, re.M))
        for layer, number in LAYERS.items():
            self.assertEqual(int(layers[layer]), number, layer)

    def test_rule_values(self):
        names = {
            "Well.2": "well_gap",
            "Well.4": "well_width",
            "Poly.1": "gate_width",
            "Poly.2": "gate_spacing",
            "Poly.3": "endcap",
            "Poly.4": "gate_active_enclosure",
            "Poly.5": "poly_to_active",
            "Poly.6": "field_poly_spacing",
            "Active.1": "active_width",
            "Active.2": "active_spacing",
            "Active.3": "well_enclosure",
            "Implant.3": "implant_width_space",
            "Implant.4": "implant_width_space",
            "Contact.1": "cut",
            "Via1.1": "cut",
            "Contact.2": "cut_space",
            "Via1.2": "cut_space",
            "Contact.4": "contact_active",
            "Contact.5": "contact_poly",
            "Contact.6": "contact_to_poly",
            "Metal1.1": "metal1_width",
            "Metal1.2": "metal1_space",
            "Metal2.1": "metal2_width",
            "Metal2.2": "metal2_space",
            "Metal1.5": "wide_metal_spacing",
            "Metal2.5": "wide_metal_spacing",
        }
        for label, key in names.items():
            with self.subTest(label=label):
                block = self.deck.split(label + " {", 1)[1].split("}", 1)[0]
                value = re.search(r"<\s*([\d.]+)", block).group(1)
                self.assertAlmostEqual(float(value) * 1000, RULES_NM[key])
        for label in ("Metal1.3", "Metal1.4", "Metal2.3"):
            block = self.deck.split(label + " {", 1)[1].split("}", 1)[0]
            self.assertEqual(
                [float(v) * 1000 for v in re.findall(r"([\d.]+) OPPOSITE", block)],
                [RULES_NM["enclosure_opposite"]] * 2,
            )
