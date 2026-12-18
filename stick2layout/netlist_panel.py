# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Netlist source and selection. Check still compares the chosen cell with the sticks."""

from PyQt6.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtGui import QFontDatabase
from PyQt6.QtWidgets import (
    QComboBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
    QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from .project import DesignError
from .schematic import parse_cell, subcircuits


class NetlistPanel(QWidget):
    """Keep netlist text, selected subcircuit and parsed ports in sync for the editor."""

    changed = pyqtSignal()
    supplies_edited = pyqtSignal()

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        row = QHBoxLayout()
        self.filename = QLabel()
        self.filename.setTextFormat(Qt.TextFormat.PlainText)
        self.filename.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.import_button = QPushButton("Import…")
        self.import_button.setToolTip("Load a CDL/SPICE netlist (Ctrl+I)")
        row.addWidget(self.filename, 1)
        row.addWidget(self.import_button)
        layout.addLayout(row)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.form = QFormLayout()
        self.selector = QComboBox()
        self.selector.setPlaceholderText("Choose a cell")
        self.selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.selector.currentIndexChanged.connect(self.choose)
        self.form.addRow("Subcircuit", self.selector)
        self.power = QLineEdit()
        self.ground = QLineEdit()
        for label, field in (("Power", self.power), ("Ground", self.ground)):
            field.setMaxLength(80)
            field.setToolTip("Clear to detect from the port names.")
            field.editingFinished.connect(self.supplies_edited)
            self.form.addRow(label, field)
        layout.addLayout(self.form)
        self.toggle = QPushButton("Edit netlist")
        self.toggle.setCheckable(True)
        layout.addWidget(self.toggle)
        self.editor = QPlainTextEdit()
        self.editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.editor.setPlaceholderText("Paste a CDL/SPICE .SUBCKT here")
        self.editor.setTabChangesFocus(True)
        self.editor.setMinimumHeight(130)
        self.editor.hide()
        self.toggle.toggled.connect(self.editor.setVisible)
        self.editor.textChanged.connect(self.edited)
        layout.addWidget(self.editor, 1)
        layout.addStretch()

    def load(self, text, name="", top=None):
        """Replace the source without emitting an edit. The caller handles loading versus import."""
        self.source_name = name
        self.filename.setText(name or "No file")
        self.filename.setToolTip(name)
        with QSignalBlocker(self.editor):
            self.editor.setPlainText(text)
        self.toggle.setChecked(False)
        self.refresh(top, explicit=True)

    def edited(self):
        self.refresh(self.top)
        self.changed.emit()

    def refresh(self, top, explicit=False):
        """Index declarations again after text changes and preserve a still-valid selection.

        Show an invalid saved or requested top so the user can correct it. During editing, select
        the only remaining cell automatically.
        """
        self.circuit = None
        self.top = top
        self.cells = {}
        text = self.editor.toPlainText()
        try:
            if text.strip():
                self.cells = subcircuits(text)
            else:
                self.top = None
                self.status.setText("Import a file or paste a netlist.")
        except DesignError as exc:
            self.status.setText(str(exc))
        with QSignalBlocker(self.selector):
            self.selector.clear()
            self.selector.addItems([cell[0] for cell in self.cells.values()])
            if self.cells:
                selected = self.cells.get((top or "").casefold())
                if selected:
                    self.top = selected[0]
                elif not explicit or not top:
                    self.top = self.selector.itemText(0) if len(self.cells) == 1 else None
                self.selector.setCurrentIndex(self.selector.findText(self.top or ""))
            self.form.setRowVisible(self.selector, len(self.cells) > 1 or
                                    (bool(self.cells) and self.selector.currentIndex() < 0))
        if self.cells:
            self.validate_cell()

    def choose(self):
        self.top = self.selector.currentText() or None
        self.validate_cell()
        self.changed.emit()

    def validate_cell(self):
        """Parse just the selected body. Clear stale suggestions if the source is incomplete."""
        self.circuit = None
        if not self.top:
            self.status.setText("Select a subcircuit.")
            return
        try:
            self.circuit = parse_cell(self.cells, self.top)
        except DesignError as exc:
            self.status.setText(str(exc))
            return
        cell = self.circuit
        self.status.setText(f"{cell.name} · {len(cell.pins)} ports · {len(cell.devices)} MOS")

    def unused_ports(self, pins):
        """Suggest unplaced ports in declaration order. The user can still type a repeated label."""
        if not self.circuit:
            return []
        used = {pin["name"].casefold() for pin in pins}
        return [name for name in self.circuit.pins if name.casefold() not in used]
