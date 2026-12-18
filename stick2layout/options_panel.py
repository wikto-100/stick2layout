# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Solver presets and optional routing constraints."""

from PyQt6.QtCore import QSignalBlocker, pyqtSignal
from PyQt6.QtWidgets import QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QPushButton, QWidget

from .rules import RULES_NM
from .solver import Options


PRESETS = {
    "Standard": Options(),
    "Nangate": Options(row_cell=True, rail_layer="metal1", rail_width_nm=170,
                       cell_height_nm=1400, nwell_y_nm=590),
}
ROW = "Metal1 (row edges)"


def distance(maximum=10000, *, auto=True):
    """Create a length input in nm. For optional dimensions, zero represents Auto."""
    box = QDoubleSpinBox()
    box.setRange(0, maximum)
    box.setSingleStep(2.5)
    box.setDecimals(1)
    box.setSuffix(" nm")
    if auto:
        box.setSpecialValueText("Auto")
    return box


class OptionsPanel(QWidget):
    """Translate preset and custom controls into the same Options used by the CLI."""

    changed = pyqtSignal()

    def __init__(self):
        super().__init__()
        form = QFormLayout(self)
        self.preset = QComboBox()
        self.preset.addItems([*PRESETS, "Custom"])
        form.addRow("Preset", self.preset)
        self.optimize = QCheckBox("Try all routing combinations")
        self.optimize.setChecked(PRESETS["Standard"].optimize)
        self.optimize.setToolTip("Search every allowed rail and signal layer combination for a smaller layout.")
        form.addRow(self.optimize)
        self.advanced = QPushButton("Advanced")
        self.advanced.setCheckable(True)
        form.addRow(self.advanced)
        self.fields = QWidget()
        controls = QFormLayout(self.fields)
        controls.setContentsMargins(0, 0, 0, 0)
        self.rails = QComboBox()
        self.rails.addItems(["Auto", "Metal1", "Metal2", ROW])
        self.rails.setToolTip("For rows, centre the Metal1 rails on the top and bottom cell edges.")
        self.signals = QComboBox()
        self.signals.addItems(["Auto", "Drawn", "Metal1", "Metal2"])
        self.signals.setToolTip("Drawn uses the metal layer drawn for each net, preferring Metal2 if both occur.")
        self.rail_w = distance(270, auto=False)
        self.cell_height = distance()
        self.nwell_y = distance()
        self.nwell_y.setToolTip("N-well bottom edge above the cell bottom. Align this across a row.")
        self.timeout = QDoubleSpinBox()
        self.timeout.setRange(0.5, 600)
        self.timeout.setDecimals(1)
        self.timeout.setSuffix(" s")
        controls.addRow("Rail layer", self.rails)
        controls.addRow("Signal layer", self.signals)
        controls.addRow("Rail width", self.rail_w)
        controls.addRow("Cell height", self.cell_height)
        controls.addRow("N-well edge", self.nwell_y)
        controls.addRow("Time limit", self.timeout)
        form.addRow(self.fields)
        self.fields.hide()
        self.advanced.toggled.connect(self.fields.setVisible)
        self.apply_preset("Standard")
        self.preset.currentTextChanged.connect(self.apply_preset)
        self.optimize.toggled.connect(self.changed)
        for box in (self.rails, self.signals):
            box.currentTextChanged.connect(self.customize)
        for box in (self.rail_w, self.cell_height, self.nwell_y, self.timeout):
            box.valueChanged.connect(self.customize)

    def apply_preset(self, name):
        """Set the routing and dimension fields together, preserving the user's search preference."""
        if name == "Custom":
            self.advanced.setChecked(True)
            return
        opts = PRESETS[name]
        for box, value in ((self.rails, ROW if opts.row_cell else opts.rail_layer.capitalize()),
                           (self.signals, opts.signal_layer.capitalize())):
            with QSignalBlocker(box):
                box.setCurrentText(value)
        for box, value in ((self.rail_w, opts.rail_width_nm), (self.cell_height, opts.cell_height_nm),
                           (self.nwell_y, opts.nwell_y_nm), (self.timeout, opts.timeout)):
            with QSignalBlocker(box):
                box.setValue(value or 0)
        self.refresh()

    def customize(self):
        """Mark a manual edit without replacing any of the current values."""
        self.preset.setCurrentText("Custom")
        self.refresh()

    def refresh(self):
        """Clamp rail width to the layer minimum and offer broader search only when choices remain."""
        layer = self.rails.currentText()
        with QSignalBlocker(self.rail_w):
            self.rail_w.setMinimum(RULES_NM["metal2_width" if layer == "Metal2" else "metal1_width"])
        rail_choices = layer == "Auto" and self.rail_w.value() >= RULES_NM["metal2_width"]
        self.optimize.setEnabled(rail_choices or self.signals.currentText() == "Auto")
        self.changed.emit()

    def options(self):
        """Turn Auto dimensions into None and validate the resulting solver inputs."""
        layer = self.rails.currentText()
        opts = Options(optimize=self.optimize.isChecked(), timeout=self.timeout.value(),
                       rail_layer="metal1" if layer == ROW else layer.lower(), row_cell=layer == ROW,
                       signal_layer=self.signals.currentText().lower(), rail_width_nm=self.rail_w.value(),
                       cell_height_nm=self.cell_height.value() or None, nwell_y_nm=self.nwell_y.value() or None)
        opts.validate()
        return opts
