# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Project validation, CDL input and transistor matching."""

import copy
from decimal import Decimal
import unittest

from stick2layout.design import (
    DesignError,
    check,
    compare,
    dimension,
    parse_schematic,
    pin_directions,
    validate_project,
)
from stick2layout.examples import example


class SchematicTests(unittest.TestCase):
    def setUp(self):
        self.project, self.source = example("INV")

    def test_equivalent_units(self):
        for value in ("90n", "90N", "90000p", ".09u", "9e-8", "0.00009m"):
            with self.subTest(value=value):
                self.assertEqual(dimension(value), Decimal(90))

    def test_invalid_dimensions(self):
        for value in ("-1n", "0", "2.01u", "W", "nan", "90nm", "1e9999999"):
            with self.subTest(value=value):
                with self.assertRaises(DesignError) as error:
                    dimension(value)
                self.assertEqual(error.exception.code, "size")

    def test_continuation_comments_and_case(self):
        source = self.source.replace("Y A GND GND", "y a gnd gnd").replace(
            "W=90n L=50n", "W = 90n $ comment\n+ L = 50n"
        )
        _, circuit, _ = check(self.project, source)
        self.assertEqual(
            pin_directions(circuit, ("gnd", "vdd")),
            {"A": "input", "Y": "output", "VDD": "inputOutput", "GND": "inputOutput"},
        )

    def test_select_top(self):
        source = self.source + example("NOR2")[1]
        for top in (None, "missing"):
            with self.subTest(top=top), self.assertRaises(DesignError):
                parse_schematic(source, top)
        self.assertEqual(parse_schematic(source, "inv").name, "INV")

    def test_bad_statements_are_design_errors(self):
        for line in (
            "()",
            "R1 A Y 10k",
            "M1 Y A",
            "M1 Y A GND GND nmos W=1u",
            "mN1 Y A GND GND nmos W=1u L=50n",
        ):
            with self.subTest(line=line), self.assertRaises(DesignError):
                parse_schematic(self.source.replace(".ENDS", line + "\n.ENDS"))

    def test_reject_ambiguous_device_parameters(self):
        for extra in ("m=2", "nf=2", "m=x", "W=100n", "nf=2 nf=1"):
            with self.subTest(extra=extra), self.assertRaises(DesignError):
                parse_schematic(self.source.replace("W=90n", "W=90n " + extra))

    def test_cell_structure(self):
        for source in (
            "+ stray",
            self.source.split(".ENDS")[0],
            self.source * 2,
            self.source.replace(".ENDS INV", ".ENDS OTHER"),
            self.source.replace("A Y VDD", "A a VDD"),
        ):
            with self.subTest(source=source), self.assertRaises(DesignError):
                parse_schematic(source)

    def test_swapping_source_and_drain_is_allowed(self):
        original = parse_schematic(self.source)
        swapped = parse_schematic(self.source.replace("Y A GND GND", "GND A Y GND"))
        devices, _ = compare(swapped, original, dimensions=True)
        self.assertEqual(set(devices), {"Mn1", "Mp1"})

    def test_bulk_and_size_mismatches_are_distinct(self):
        for source, code in (
            (self.source.replace("GND GND nmos", "GND VDD nmos"), "connectivity"),
            (self.source.replace("90n", "95n"), "size"),
        ):
            with self.subTest(code=code), self.assertRaises(DesignError) as error:
                compare(parse_schematic(source), parse_schematic(self.source), dimensions=True)
            self.assertEqual(error.exception.code, code)


class StickTests(unittest.TestCase):
    def setUp(self):
        self.project, self.source = example("INV")
        self.gate = next(s for s in self.project["sticks"] if s["layer"] == "poly")

    def test_invalid_coordinates(self):
        for value in ([1, True], [1.0, 2], [201, 0], [-201, 0], [1], None):
            with self.subTest(value=value), self.assertRaises(DesignError):
                self.gate["a"] = value
                validate_project(self.project)

    def test_duplicate_ids_across_layers(self):
        self.project["pins"][0]["id"] = self.gate["id"]
        with self.assertRaisesRegex(DesignError, "twice"):
            validate_project(self.project)

    def test_colon_in_object_id(self):
        self.gate["id"] = "poly:input"
        drawing, _, _ = check(self.project, self.source)
        self.assertIn("poly:input:nmos", drawing.dimensions)

    def test_count_columns_after_merging_segments(self):
        self.project["sticks"].remove(self.gate)
        for y in range(-4, 14):
            self.project["sticks"].append(dict(self.gate, id=f"piece{y + 4}", a=[4, y], b=[4, y + 1]))
        self.assertEqual(check(self.project, self.source)[0].columns, [4])

    def test_drawing_order_and_direction(self):
        original = copy.deepcopy(self.project)
        self.project["sticks"].reverse()
        for stick in self.project["sticks"]:
            stick["a"], stick["b"] = stick["b"], stick["a"]
        self.assertEqual(
            check(self.project, self.source)[0].dimensions, check(original, self.source)[0].dimensions
        )

    def test_disconnected_metal(self):
        self.project["sticks"].append(dict(id="unused", layer="metal1", a=[50, 50], b=[52, 50]))
        with self.assertRaises(DesignError) as error:
            check(self.project, self.source)
        self.assertEqual(error.exception.entities, ("unused",))

    def test_missing_contact(self):
        self.project["cuts"].pop(0)
        with self.assertRaisesRegex(DesignError, "gate has no contact"):
            check(self.project, self.source)

    def test_reject_duplicate_vias(self):
        via = next(c for c in self.project["cuts"] if c["kind"] == "via1")
        self.project["cuts"].append(dict(via, id="second"))
        with self.assertRaises(DesignError):
            check(self.project, self.source)
