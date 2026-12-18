# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Qt tests use isolated settings and run without a display."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from stick2layout.design import load_project
from stick2layout.examples import example


class Editor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = tempfile.TemporaryDirectory()
        cls.addClassCleanup(config.cleanup)
        env = patch.dict(os.environ, QT_QPA_PLATFORM="offscreen", XDG_CONFIG_HOME=config.name)
        env.start()
        cls.addClassCleanup(env.stop)
        from PyQt6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication(["stick2layout-tests"])

    def setUp(self):
        from stick2layout.app import Window

        self.window = Window(sample="NAND2")
        self.addCleanup(self.close_window)

    def close_window(self):
        self.window.document.dirty = False
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def test_blank_launch_new_and_file_name(self):
        from stick2layout.app import Window

        w = Window()
        self.assertEqual(w.project["sticks"], [])
        self.assertFalse(w.document.dirty)
        self.assertFalse(w.netlist.editor.toPlainText())
        w.open_example("INV")
        with patch("stick2layout.app.QInputDialog.getText", side_effect=AssertionError):
            w.new_project()
        self.assertEqual(w.project["name"], "untitled")
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "my cell.stick.json"
            self.assertTrue(w.write_project(path))
            self.assertEqual(load_project(path)["name"], "my_cell")
        w.close()

    def test_select_top_and_preserve_manual_supply(self):
        w = self.window
        w.new_project()
        panel = w.netlist
        panel.toggle.click()
        self.assertFalse(panel.editor.isHidden())
        inv = example("INV")[1].replace("VDD", "VPWR").replace("GND", "VSS!")
        panel.editor.setPlainText(inv)
        self.assertTrue(panel.selector.isHidden())
        self.assertEqual(w.project["name"], "INV")
        self.assertEqual(w.project["supplies"], {"power": "VPWR", "ground": "VSS!"})
        panel.power.setText("VCC")
        panel.power.editingFinished.emit()
        panel.editor.setPlainText(inv + "\n" + example("NAND2")[1])
        self.assertFalse(panel.selector.isHidden())
        self.assertEqual(panel.top, "INV")
        panel.selector.setCurrentText("NAND2")
        self.assertEqual(w.project["name"], "NAND2")
        self.assertEqual(w.project["supplies"], {"power": "VCC", "ground": "GND"})
        w.undo()
        self.assertEqual(panel.power.text(), "VDD")
        self.assertEqual(w.project["name"], "NAND2")
        w.redo()
        self.assertEqual(panel.power.text(), "VCC")
        panel.power.clear()
        w.update_supplies()
        self.assertEqual(panel.power.text(), "VDD")

    def test_import_needs_choice_and_round_trips(self):
        from stick2layout.app import Window

        w = self.window
        w.new_project()
        with tempfile.TemporaryDirectory() as work:
            cdl = Path(work) / "gates.cdl"
            cdl.write_text(example("INV")[1] + "\n" + example("NAND2")[1])
            with patch("stick2layout.app.QFileDialog.getOpenFileName", return_value=(str(cdl), "")):
                w.import_cdl()
            self.assertIsNone(w.netlist.top)
            self.assertIsNone(w.netlist.circuit)
            self.assertEqual(w.project["name"], "gates")
            self.assertFalse(w.netlist.selector.isHidden())
            w.netlist.selector.setCurrentText("INV")
            self.assertEqual(w.project["name"], "INV")
            path = Path(work) / "cell.stick.json"
            self.assertTrue(w.write_project(path))
            reopened = Window(project=path)
            self.assertEqual(reopened.netlist.top, "INV")
            self.assertEqual(reopened.netlist.circuit.name, "INV")
            self.assertTrue(reopened.netlist.editor.isHidden())
            reopened.close()

    def test_pin_layer_and_unused_ports(self):
        w = self.window
        w.new_project()
        w.netlist.editor.setPlainText(example("INV")[1])
        w.add_stick("metal1", (1, 0), (3, 0))
        w.add_stick("metal2", (2, -1), (2, 1))
        with patch("stick2layout.app.QInputDialog.getItem", return_value=("a", True)) as ask:
            w.add_point("pin", (1, 0))
            self.assertEqual(ask.call_args.args[3:], (["A", "Y", "VDD", "GND"], 0, True))
        self.assertEqual(w.project["pins"][0]["layer"], "metal1")
        with patch("stick2layout.app.QInputDialog.getItem", side_effect=[("Metal2", True), ("Y", True)]) as ask:
            w.add_point("pin", (2, 0))
            self.assertEqual(ask.call_args_list[0].args[3:], (["Metal1", "Metal2"], 0, False))
            self.assertEqual(ask.call_args_list[1].args[3], ["Y", "VDD", "GND"])
        self.assertEqual(w.project["pins"][1]["layer"], "metal2")
        w.filters["sticks"].add("metal1")
        with patch("stick2layout.app.QInputDialog.getItem", return_value=("manual", True)) as ask:
            w.add_point("pin", (1, 0))
            w.add_point("pin", (2, 0))
            ask.assert_called_once()
        self.assertEqual(w.project["pins"][-1]["name"], "manual")
        self.assertEqual(w.project["pins"][-1]["layer"], "metal2")

    def test_pin_without_netlist_and_cancel(self):
        w = self.window
        w.new_project()
        w.add_stick("metal2", (1, 0), (3, 0))
        with patch("stick2layout.app.QInputDialog.getText", side_effect=[("", False), ("OUT", True)]):
            w.add_point("pin", (2, 0))
            self.assertFalse(w.project["pins"])
            w.add_point("pin", (2, 0))
        self.assertEqual(w.project["pins"][0]["name"], "OUT")

    def test_change_clears_layout_with_one_redraw(self):
        w = self.window
        w.result = object()
        w.mode = "layout"
        with patch.object(w.canvas, "render_sticks", wraps=w.canvas.render_sticks) as draw:
            w.add_stick("metal1", (1, 2), (4, 2))
            draw.assert_called_once()
        self.assertIsNone(w.result)
        self.assertEqual(w.mode, "sticks")

    def test_undo_redo_and_branch(self):
        w = self.window
        count = len(w.project["sticks"])
        w.add_stick("metal1", (1, 2), (4, 2))
        w.undo()
        self.assertEqual(len(w.project["sticks"]), count)
        w.redo()
        self.assertEqual(len(w.project["sticks"]), count + 1)
        w.undo()
        w.add_stick("metal1", (1, 3), (4, 3))
        self.assertFalse(w.document.redo_history)

    def test_save_round_trip(self):
        w = self.window
        w.netlist.editor.appendPlainText("* comment")
        self.assertTrue(w.document.dirty)
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "cell.stick.json"
            self.assertTrue(w.write_project(path))
            saved = load_project(path)
            self.assertEqual(saved["schematic"]["top"], "NAND2")
            self.assertEqual(saved["schematic"]["text"].strip(), w.netlist.editor.toPlainText().strip())
            self.assertFalse(w.document.dirty)

    def test_out_of_bounds_move_keeps_history_clean(self):
        w = self.window
        w.move_entity(w.project["pins"][0]["id"], 500, 0)
        self.assertFalse(w.document.history)
        self.assertFalse(w.document.dirty)

    def test_invalid_netlist_disables_export(self):
        w = self.window
        self.assertTrue(w.check_circuit())
        w.result = object()
        w.act_export.setEnabled(True)
        w.netlist.editor.setPlainText("broken")
        self.assertFalse(w.check_circuit())
        self.assertIsNone(w.result)
        self.assertFalse(w.act_export.isEnabled())

    def test_preset_is_locked_while_solving(self):
        w = self.window
        preset = w.options.preset
        w.busy_state(True)
        self.assertFalse(preset.isEnabled())
        w.busy_state(False)
        self.assertTrue(preset.isEnabled())
        preset.setCurrentText("Nangate")
        opts = w.options.options()
        self.assertTrue(opts.row_cell)
        self.assertEqual((opts.rail_layer, opts.rail_width_nm, opts.cell_height_nm, opts.nwell_y_nm),
                         ("metal1", 170, 1400, 590))

    def test_custom_routing_and_restore_defaults(self):
        from stick2layout.solver import Options

        panel = self.window.options
        self.assertTrue(panel.fields.isHidden())
        self.assertEqual(panel.options(), Options())
        panel.preset.setCurrentText("Nangate")
        panel.rails.setCurrentText("Metal2")
        self.assertEqual(panel.preset.currentText(), "Custom")
        self.assertFalse(panel.fields.isHidden())
        self.assertEqual(panel.rail_w.minimum(), 70)
        self.assertFalse(panel.options().row_cell)
        panel.preset.setCurrentText("Standard")
        self.assertEqual(panel.rail_w.minimum(), 65)
        self.assertEqual(panel.options(), Options())

    def test_search_toggle_needs_multiple_choices(self):
        w = self.window.options
        w.signals.setCurrentText("Drawn")
        self.assertTrue(w.optimize.isEnabled())
        w.rail_w.setValue(65)
        self.assertFalse(w.optimize.isEnabled())
        w.rail_w.setValue(70)
        self.assertTrue(w.optimize.isEnabled())
        w.rails.setCurrentText("Metal1")
        self.assertFalse(w.optimize.isEnabled())
        w.signals.setCurrentText("Auto")
        self.assertTrue(w.optimize.isEnabled())

    def test_generate_checks_once_and_reports_errors(self):
        from PyQt6.QtTest import QTest
        from stick2layout.design import check

        w = self.window
        w.project["pins"][0]["at"] = [199, 199]
        self.assertFalse(w.act_layout.isEnabled())
        self.assertFalse(w.act_stop.isVisible())
        with (
            patch("stick2layout.app.check", side_effect=AssertionError("duplicate check")),
            patch("stick2layout.engine.check", wraps=check) as engine_check,
        ):
            w.generate()
            self.assertTrue(w.act_stop.isVisible())
            for _ in range(100):
                if w.worker is None:
                    break
                QTest.qWait(10)
            self.assertIsNone(w.worker)
            engine_check.assert_called_once()
        self.assertFalse(w.act_stop.isVisible())
        self.assertEqual(w.canvas.problem_ids, {w.project["pins"][0]["id"]})
        self.assertFalse(w.act_export.isEnabled())

    def test_close_cancels_then_respects_unsaved_changes(self):
        from PyQt6.QtWidgets import QMessageBox
        from unittest.mock import Mock

        w = self.window
        w.show()
        w.document.dirty = True
        worker = w.worker = Mock()
        self.assertFalse(w.close())
        worker.cancelled.set.assert_called_once()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Cancel):
            w.finished()
        self.assertTrue(w.isVisible())
        self.assertTrue(w.document.dirty)
        self.assertFalse(w.close_pending)

    def test_export_saves_only_skill_and_preserves_cell_name(self):
        from PyQt6.QtCore import QTimer
        from unittest.mock import Mock

        w = self.window
        w.result = Mock(report={"schematic_subcircuit": "INV"})
        self.app.clipboard().setText("original")
        with tempfile.TemporaryDirectory() as work:
            w.document.netlist_dir = Path(work)

            def save():
                dialog = self.app.activeModalWidget()
                dialog.selectFile("my inverter")
                dialog.accept()

            QTimer.singleShot(0, save)
            w.export()
            w.result.export.assert_called_once_with(skill=Path(work) / "my inverter.il", cell="INV")
            self.assertEqual(self.app.clipboard().text(), "original")

    def test_cancelled_export_keeps_existing_script(self):
        from PyQt6.QtCore import QTimer
        from unittest.mock import Mock

        w = self.window
        w.result = Mock(report={"schematic_subcircuit": "INV"})
        with tempfile.TemporaryDirectory() as work:
            w.document.netlist_dir = Path(work)
            path = w.document.netlist_dir / "INV.il"
            path.write_text("existing")
            QTimer.singleShot(0, lambda: self.app.activeModalWidget().reject())
            w.export()
            w.result.export.assert_not_called()
            self.assertEqual(path.read_text(), "existing")
