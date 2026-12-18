# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Desktop editor. All circuit and geometry work goes through the same engine as the CLI."""
from copy import deepcopy
from pathlib import Path
import threading
import uuid

from PyQt6.QtCore import QPointF, QSettings, QSignalBlocker, QSize, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QAction, QActionGroup, QColor, QIcon, QKeySequence, QPainter, QPalette, QPen, QPixmap,
    QPolygonF,
)
from PyQt6.QtWidgets import (
    QApplication, QDockWidget, QFileDialog, QFrame,
    QFormLayout, QHBoxLayout, QInputDialog, QLabel, QListWidget, QListWidgetItem, QMainWindow,
    QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QStyle, QTabBar,
    QToolBar, QToolButton, QVBoxLayout, QWidget,
)

from .canvas import Canvas, COLORS, LAYER_NAMES, MASK_LAYERS, MASK_NAMES
from .design import CELL_NAME, DesignError, blank, check, load_project, project_schematic, points, valid_name
from .engine import failure_reason, solve
from .examples import NAMES, example
from .document import Document
from .netlist_panel import NetlistPanel
from .options_panel import OptionsPanel
from .project import METALS
from . import theme

TOOLS = [  # key, toolbar text, tooltip, shortcut
    ("select", "Select", "Select and move", "V"),
    ("ndiff", "N diff", "NMOS diffusion", "1"),
    ("pdiff", "P diff", "PMOS diffusion", "2"),
    ("poly", "Poly", "Poly gate (vertical) or strap joining gates (horizontal)", "3"),
    ("metal1", "Metal1", "Metal1 wire", "4"),
    ("metal2", "Metal2", "Metal2 wire", "5"),
    ("contact", "Contact", "Contact (Metal1 to diffusion or poly)", "C"),
    ("via1", "Via1", "Via1 (Metal1 to Metal2)", "I"),
    ("pin", "Pin", "Pin on a metal stick", "P"),
    ("erase", "Erase", "Erase", "E"),
]
HINTS = {
    "select": "Click an object to select it, drag to move it, Delete to remove it.",
    "poly": "Vertical: a gate across both rows. Horizontal: a strap joining the gates it touches, "
            "above, below or between the rows.",
    "contact": "Click where a Metal1 stick crosses diffusion or poly.",
    "via1": "Click where a Metal1 and a Metal2 stick meet.",
    "pin": "Click a metal stick, then choose or type a port name.",
    "erase": "Click a stick, cut or pin to remove it.",
}
STATUS_TEXT = {
    "OPTIMAL": "Optimal",
    "FEASIBLE": "Valid, not proven minimal",
}


def text_color():
    return QApplication.palette().color(QPalette.ColorRole.WindowText)


def tool_icon(key, size=20):
    """Small drawn icons: a stick in the layer colour, or a cut/pin symbol."""
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    fg = text_color()
    c = QColor(COLORS.get("metal1" if key == "pin" else key, fg.name()))
    s = size
    if key == "select":
        p.setPen(QPen(fg, 1.2))
        p.setBrush(fg)
        p.drawPolygon(QPolygonF([QPointF(5, 3), QPointF(5, 16), QPointF(8.5, 12.5), QPointF(11, 17.5),
                                 QPointF(13, 16.5), QPointF(10.5, 11.5), QPointF(15, 11.5)]))
    elif key in ("ndiff", "pdiff"):
        p.setPen(QPen(c, 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(4, s // 2, s - 4, s // 2)
    elif key == "poly":
        p.setPen(QPen(c, 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(s // 2, 3, s // 2, s - 3)
    elif key in ("metal1", "metal2"):
        p.setPen(QPen(c, 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(4, s - 6, s // 2, s - 6)
        p.drawLine(s // 2, s - 6, s // 2, 5)
        p.drawLine(s // 2, 5, s - 4, 5)
    elif key == "contact":
        p.setPen(QPen(fg, 1.6))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(5, 5, s - 10, s - 10)
        p.drawLine(5, 5, s - 5, s - 5)
        p.drawLine(5, s - 5, s - 5, 5)
    elif key == "via1":
        p.setPen(QPen(c, 1.8))
        p.drawRect(4, 4, s - 8, s - 8)
        p.drawLine(4, s - 4, s - 4, 4)
    elif key == "pin":
        p.setPen(QPen(c, 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(3, s - 5, s - 3, s - 5)
        p.setPen(QPen(fg, 1.6))
        p.setBrush(QApplication.palette().color(QPalette.ColorRole.Base))
        p.drawEllipse(QPointF(s / 2, s - 5), 3.2, 3.2)
        p.drawLine(int(s / 2), s - 9, int(s / 2), 3)
    elif key == "erase":
        p.setPen(QPen(fg, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(5, 5, s - 5, s - 5)
        p.drawLine(5, s - 5, s - 5, 5)
    p.end()
    return QIcon(pix)


def swatch(layer, size=14):
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setPen(QPen(QColor(COLORS[layer]).darker(130), 1))
    p.setBrush(QColor(COLORS[layer]))
    p.drawRect(1, 1, size - 3, size - 3)
    p.end()
    return QIcon(pix)


class Worker(QThread):
    """Run one solve on a snapshot. Signals carry progress, the Build or an error back to Qt."""

    notice = pyqtSignal(str)
    complete = pyqtSignal(object)
    error = pyqtSignal(str, str, object)  # title, detail, entities to highlight

    def __init__(self, project, source, top, options):
        super().__init__()
        self.args = (project, source, top, options)
        self.cancelled = threading.Event()

    def run(self):
        try:
            self.complete.emit(solve(*self.args, progress=self.notice.emit, cancelled=self.cancelled))
        except DesignError as exc:
            self.error.emit("Check failed", str(exc), exc.entities)
        except Exception as exc:  # report solver, KLayout or file errors in the window instead of losing them
            self.error.emit("Generation failed", f"{type(exc).__name__}: {exc}", ())


class Window(QMainWindow):
    """Coordinate the editable Document, the two canvas views and the current verified Build.

    Edits invalidate the result. View changes can redraw either scene without changing the document.
    Only the worker runs the solver.
    """

    def __init__(self, project=None, source=None, top=None, sample=None):
        super().__init__()
        theme.apply(QApplication.instance())
        self.resize(1300, 840)
        self.setMinimumSize(900, 600)
        self.worker = None
        self.close_pending = False
        self.result = None
        self.mode = "sticks"
        self.filters = {"sticks": set(), "layout": {"pimplant", "nimplant", "vtg"}}
        self.build_ui()
        if project:
            data = load_project(project)
            if source:
                text, name = source.read_text(encoding="utf-8"), source.name
            else:
                text, name, stored_top = project_schematic(project, data)
                top = top or stored_top
            self.set_project(data, text, Path(project), name, top)
        elif source:
            self.set_project(blank(), source.read_text(encoding="utf-8"), None, source.name, top)
            self.document.netlist_dir = source.resolve().parent
        elif sample:
            data, text = example(sample)
            self.set_project(data, text, source_name=f"{sample}.cdl (example)", top=top)
        else:
            self.set_project(blank())
        settings = QSettings()
        if settings.value("geometry"):
            self.restoreGeometry(settings.value("geometry"))
        if settings.value("window_state"):
            self.restoreState(settings.value("window_state"))
        QTimer.singleShot(100, self.canvas.fit)

    # ----- construction -------------------------------------------------------------------

    def action(self, text, slot, shortcut=None, theme=None, standard=None, tip=None):
        """Create a shared action so menus, toolbar buttons and shortcuts use the same handler."""
        a = QAction(text, self)
        if shortcut:
            a.setShortcut(QKeySequence(shortcut))
        icon = QIcon.fromTheme(theme) if theme else QIcon()
        if icon.isNull() and standard is not None:
            icon = self.style().standardIcon(standard)
        if not icon.isNull():
            a.setIcon(icon)
        if tip:
            a.setStatusTip(tip)
        a.triggered.connect(slot)
        return a

    def build_ui(self):
        SP = QStyle.StandardPixmap
        # Central area: view tabs above the canvas.
        central = QWidget()
        box = QVBoxLayout(central)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        self.tabs = QTabBar()
        self.tabs.setDocumentMode(True)
        self.tabs.setExpanding(False)
        self.tabs.addTab("Sticks")
        self.tabs.addTab("Layout")
        self.tabs.setTabEnabled(1, False)
        self.tabs.currentChanged.connect(lambda i: self.switch("layout" if i else "sticks"))
        box.addWidget(self.tabs)
        self.canvas = Canvas()
        box.addWidget(self.canvas, 1)
        self.setCentralWidget(central)
        self.canvas.add_stick.connect(self.add_stick)
        self.canvas.add_point.connect(self.add_point)
        self.canvas.selection.connect(self.select_entity)
        self.canvas.remove_item.connect(self.delete_entity)
        self.canvas.move_item.connect(self.move_entity)
        self.canvas.pointer.connect(lambda x, y: self.coords.setText(f"x {x}, y {y}"))
        self.canvas.scale_changed.connect(lambda s: self.zoom.setText(s))

        # Actions.
        self.act_new = self.action("&New Diagram", self.new_project, "Ctrl+N", "document-new", SP.SP_FileIcon)
        self.act_open = self.action("&Open…", self.open_file, "Ctrl+O", "document-open", SP.SP_DialogOpenButton)
        self.act_save = self.action("&Save", self.save_file, "Ctrl+S", "document-save", SP.SP_DialogSaveButton)
        self.act_save_as = self.action("Save &As…", self.save_as, "Ctrl+Shift+S", "document-save-as")
        self.act_import = self.action("&Import Netlist…", self.import_cdl, "Ctrl+I", "document-import")
        self.act_export = self.action("&Export SKILL…", self.export, "Ctrl+E", "document-export", SP.SP_DriveFDIcon,
                                      "Save the generated layout as a Virtuoso SKILL script (.il)")
        self.act_quit = self.action("&Quit", self.close, "Ctrl+Q", "application-exit")
        self.act_undo = self.action("&Undo", self.undo, "Ctrl+Z", "edit-undo", SP.SP_ArrowBack)
        self.act_redo = self.action("&Redo", self.redo, "Ctrl+Shift+Z", "edit-redo", SP.SP_ArrowForward)
        self.act_check = self.action("&Check", self.check_circuit, "Ctrl+Return", "dialog-ok-apply",
                                     SP.SP_DialogApplyButton, "Compare the drawing with the netlist")
        self.act_generate = self.action("&Generate", self.generate, "Ctrl+G", "system-run", SP.SP_MediaPlay,
                                        "Search for the smallest layout that passes DRC and extraction")
        self.act_stop = self.action("&Stop", self.cancel, "Esc", "process-stop", SP.SP_BrowserStop)
        self.act_fit = self.action("&Fit to Window", self.canvas.fit, "F", "zoom-fit-best")
        self.act_fit.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.canvas.addAction(self.act_fit)
        self.act_sticks = self.action("S&ticks", lambda: self.switch("sticks"), "Ctrl+1")
        self.act_layout = self.action("&Layout", lambda: self.switch("layout"), "Ctrl+2")
        self.act_stop.setVisible(False)

        # Menus.
        bar = self.menuBar()
        m = bar.addMenu("&File")
        m.addActions([self.act_new, self.act_open])
        examples = m.addMenu("Open &Example")
        for name in NAMES:
            examples.addAction(self.action(name, lambda _=False, n=name: self.open_example(n)))
        m.addSeparator()
        m.addActions([self.act_save, self.act_save_as])
        m.addSeparator()
        m.addActions([self.act_import, self.act_export])
        m.addSeparator()
        m.addAction(self.act_quit)
        m = bar.addMenu("&Edit")
        m.addActions([self.act_undo, self.act_redo])
        self.view_menu = bar.addMenu("&View")
        self.view_menu.addActions([self.act_sticks, self.act_layout, self.act_fit])
        self.view_menu.addSeparator()
        m = bar.addMenu("&Tools")
        m.addActions([self.act_check, self.act_generate, self.act_stop])
        m = bar.addMenu("&Help")
        m.addAction(self.action("&Keyboard Shortcuts", self.show_shortcuts))
        m.addAction(self.action("&About stick2layout", self.show_about))

        # Main toolbar.
        tb = QToolBar("Main")
        tb.setObjectName("main_toolbar")
        tb.setMovable(False)
        tb.setIconSize(QSize(20, 20))
        tb.addActions([self.act_new, self.act_open, self.act_save])
        tb.addSeparator()
        tb.addActions([self.act_undo, self.act_redo])
        tb.addSeparator()
        tb.addActions([self.act_check, self.act_generate, self.act_stop])
        tb.addSeparator()
        tb.addAction(self.act_export)
        for a in (self.act_check, self.act_generate, self.act_stop, self.act_export):
            tb.widgetForAction(a).setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(tb)

        # Drawing tools: one checkable action each; the single-key shortcuts only act on the canvas.
        tools = QToolBar("Draw")
        tools.setObjectName("draw_toolbar")
        tools.setIconSize(QSize(20, 20))
        tools.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        group = QActionGroup(self)
        self.tool_actions = {}
        for key, text, tip, shortcut in TOOLS:
            a = QAction(tool_icon(key), text, self)
            a.setCheckable(True)
            a.setShortcut(QKeySequence(shortcut))
            a.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            a.setToolTip(f"{tip} ({shortcut})")
            a.triggered.connect(lambda _=False, k=key: self.select_tool(k))
            group.addAction(a)
            tools.addAction(a)
            self.canvas.addAction(a)
            self.tool_actions[key] = a
            if key == "select":
                tools.addSeparator()
            if key == "metal2" or key == "via1":
                tools.addSeparator()
        for a in tools.actions():
            w = tools.widgetForAction(a)
            if isinstance(w, QToolButton):
                w.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.tool_actions["select"].setChecked(True)
        self.addToolBar(Qt.ToolBarArea.LeftToolBarArea, tools)

        # Docks.
        self.netlist = NetlistPanel()
        self.netlist.import_button.clicked.connect(self.import_cdl)
        self.netlist.changed.connect(self.schematic_edited)
        self.netlist.supplies_edited.connect(self.update_supplies)
        self.options = OptionsPanel()
        self.options.changed.connect(self.invalidate)
        right = [self.dock("Netlist", "netlist_dock", self.netlist, scroll=True),
                 self.dock("Options", "options_dock", self.options, scroll=True), self.results_dock()]
        for d in right:
            self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, d)
        layers = self.layers_dock()
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, layers)
        self.resizeDocks([layers, right[0]], [150, 360], Qt.Orientation.Horizontal)
        self.resizeDocks(right, [260, 165, 295], Qt.Orientation.Vertical)
        self.panels = right
        for button in (self.netlist.toggle, self.options.advanced, self.details):
            button.toggled.connect(self.resize_panels)

        # Status bar.
        status = self.statusBar()
        self.busy = QProgressBar()
        self.busy.setRange(0, 0)
        self.busy.setMaximumWidth(120)
        self.busy.setMaximumHeight(14)
        self.busy.hide()
        self.coords = QLabel()
        self.zoom = QLabel()
        for w in (self.busy, self.coords, self.zoom):
            status.addPermanentWidget(w)

    def dock(self, title, name, widget, scroll=False):
        """Register a movable panel with a stable name for saved layouts and the View menu."""
        d = QDockWidget(title, self)
        d.setObjectName(name)
        if scroll:  # panels of fixed rows scroll instead of being squeezed when the window is short
            area = QScrollArea()
            area.setWidget(widget)
            area.setWidgetResizable(True)
            area.setFrameShape(QFrame.Shape.NoFrame)
            area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            widget = area
        d.setWidget(widget)
        d.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetMovable
                      | QDockWidget.DockWidgetFeature.DockWidgetClosable
                      | QDockWidget.DockWidgetFeature.DockWidgetFloatable)
        self.view_menu.addAction(d.toggleViewAction())
        return d

    def resize_panels(self):
        """Redistribute dock space when a collapsed form is opened or closed."""
        if not self.isVisible():
            return
        docks = [dock for dock in self.panels if dock.isVisible() and not dock.isFloating()]
        heights = [dock.widget().widget().minimumSizeHint().height() + 42 for dock in docks]
        if docks:
            self.resizeDocks(docks, heights, Qt.Orientation.Vertical)

    def results_dock(self):
        w = QWidget()
        v = QVBoxLayout(w)
        head = QHBoxLayout()
        self.status_icon = QLabel()
        self.status_title = QLabel()
        self.status_title.setTextFormat(Qt.TextFormat.PlainText)
        font = self.status_title.font()
        font.setBold(True)
        self.status_title.setFont(font)
        self.status_title.setWordWrap(True)
        head.addWidget(self.status_icon, 0, Qt.AlignmentFlag.AlignTop)
        head.addWidget(self.status_title, 1)
        v.addLayout(head)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(self.message)
        self.metrics_box = QWidget()
        self.metrics = QFormLayout(self.metrics_box)
        self.metrics.setContentsMargins(0, 4, 0, 0)
        self.metric_labels = {}
        for key in ("Status", "Size", "Lower bound", "Routing", "Checks", "Time"):
            value = QLabel()
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.metrics.addRow(key + ":", value)
            self.metric_labels[key] = value
        self.details = QPushButton("Details")
        self.details.setCheckable(True)
        self.details.toggled.connect(self.toggle_details)
        self.metrics.addRow(self.details)
        self.toggle_details(False)
        self.metrics_box.hide()
        v.addWidget(self.metrics_box)
        v.addStretch()
        return self.dock("Results", "results_dock", w, scroll=True)

    def toggle_details(self, visible):
        for key in ("Status", "Lower bound", "Routing", "Time"):
            self.metrics.setRowVisible(self.metric_labels[key], visible)

    def layers_dock(self):
        self.layer_list = QListWidget()
        self.layer_list.itemChanged.connect(self.layer_toggled)
        return self.dock("Layers", "layers_dock", self.layer_list)

    # ----- messages -------------------------------------------------------------------------

    def notify(self, title, detail="", level="info"):
        icons = {"ok": QStyle.StandardPixmap.SP_DialogApplyButton,
                 "error": QStyle.StandardPixmap.SP_MessageBoxWarning,
                 "info": QStyle.StandardPixmap.SP_MessageBoxInformation,
                 "busy": QStyle.StandardPixmap.SP_BrowserReload}
        self.status_icon.setPixmap(self.style().standardIcon(icons[level]).pixmap(18, 18))
        self.status_title.setText(title)
        self.message.setText(detail)
        self.message.setVisible(bool(detail))
        self.statusBar().showMessage(title, 6000)

    def show_metrics(self, r):
        v = r["verification"]
        signals = "signals as drawn" if r["signal_layer"] == "drawn" else f"{r['signal_layer'].capitalize()} signals"
        values = {
            "Status": STATUS_TEXT.get(r["status"], r["status"]),
            "Size": f"{r['width_nm']:g} × {r['height_nm']:g} nm, {r['area_um2']:.6g} µm²",
            "Lower bound": f"{r['lower_bound_um2']:.6g} µm²" if r["lower_bound_um2"] is not None else "unknown",
            "Routing": f"{r['power_layer'].capitalize()} rails {r['rail_width_nm']:g} nm"
                       + (f" on the edges, N-well edge {r['nwell_y_nm']:g} nm" if r.get("row_cell") else "")
                       + f"; {signals}",
            "Checks": f"{v['drc_violations']} DRC violations, extraction "
                      + ("matches the netlist" if v["extraction_match"] else "differs from the netlist"),
            "Time": f"{r['seconds']:g} s",
        }
        for key, value in values.items():
            self.metric_labels[key].setText(value)
        self.metric_labels["Status"].setToolTip(
            "No smaller layout exists for these options." if r["status"] == "OPTIMAL"
            else "A smaller layout may exist. Raise the time limit to search further.")
        self.metrics_box.show()

    # ----- project state --------------------------------------------------------------------

    def set_project(self, data, source="", filename=None, source_name="", top=None):
        """Replace the drawing and netlist together, clearing history, selection and generated data."""
        self.document = Document(data, filename)
        self.netlist.load(source, source_name, top)
        self.sync_netlist()
        self.canvas.selected = ""
        self.invalidate(redraw=True, fit=True)
        self.set_titles()
        self.select_tool("select")

    @property
    def project(self):
        return self.document.project

    def set_titles(self):
        self.setWindowTitle(f"{self.project['name']}[*]")  # Qt appends the application display name
        self.setWindowModified(self.document.dirty)
        idle = self.worker is None
        self.act_undo.setEnabled(bool(self.document.history) and idle)
        self.act_redo.setEnabled(bool(self.document.redo_history) and idle)

    def keep_changes(self):
        """Return whether an operation that replaces the current document may continue."""
        if not self.document.dirty:
            return True
        buttons = QMessageBox.StandardButton
        reply = QMessageBox.question(self, "Unsaved changes",
                                     f"Save changes to {self.project['name']} before closing it?",
                                     buttons.Save | buttons.Discard | buttons.Cancel, buttons.Save)
        if reply == buttons.Save:
            return self.save_file()
        return reply == buttons.Discard

    def new_project(self):
        if self.worker or not self.keep_changes():
            return
        self.set_project(blank())

    def folder(self):
        """Where file dialogs start: the open project's folder, else its netlist's, else the last one used."""
        if self.document.filename:
            return Path(self.document.filename).parent
        if self.document.netlist_dir and self.document.netlist_dir.is_dir():
            return self.document.netlist_dir
        last = QSettings().value("last_folder", "")
        return Path(last) if last and Path(last).is_dir() else Path.home()

    def remember_folder(self, path):
        QSettings().setValue("last_folder", str(Path(path).parent))

    def open_file(self):
        if self.worker or not self.keep_changes():
            return
        path, _ = QFileDialog.getOpenFileName(self, "Open Diagram", str(self.folder()),
                                              "Stick diagrams (*.stick.json *.json)")
        if not path:
            return
        path = Path(path)
        try:
            data = load_project(path)
            text, name, top = project_schematic(path, data)
            self.set_project(data, text, path, name, top)
            self.remember_folder(path)
        except (DesignError, OSError, UnicodeError) as exc:
            QMessageBox.warning(self, "Open Diagram", f"Cannot open {path.name}:\n{exc}")

    def open_example(self, name):
        if self.worker or not self.keep_changes():
            return
        data, source = example(name)
        self.set_project(data, source, source_name=f"{name}.cdl (example)")

    def save_file(self):
        if self.document.filename is None:
            return self.save_as()
        return self.write_project(self.document.filename)

    def save_as(self):
        default = self.document.filename or (self.folder() / (self.project["name"] + ".stick.json"))
        path, _ = QFileDialog.getSaveFileName(self, "Save Diagram", str(default), "Stick diagrams (*.stick.json)")
        if not path:
            return False
        p = Path(path)
        return self.write_project(p if p.name.endswith(".json") else p.with_suffix(".stick.json"))

    def write_project(self, path):
        """Commit any pending supply edits and save the current editor text with the drawing."""
        path = Path(path)
        try:
            self.update_supplies()
            self.document.save(path, self.netlist.editor.toPlainText(), self.netlist.top, self.netlist.source_name)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Save Diagram", f"Cannot save {path.name}:\n{exc}")
            return False
        self.remember_folder(path)
        self.set_titles()
        self.statusBar().showMessage(f"Saved {path}", 4000)
        return True

    def import_cdl(self):
        if self.worker:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Import Netlist", str(self.folder()),
                                              "Netlists (*.cdl *.sp *.spi *.cir *.spice *.net);;All files (*)")
        if not path:
            return
        try:
            src = Path(path)
            self.netlist.load(src.read_text(encoding="utf-8"), src.name)
            self.schematic_edited()
            self.document.netlist_dir = src.resolve().parent
        except (UnicodeError, OSError) as exc:
            QMessageBox.warning(self, "Import Netlist", f"Cannot read {Path(path).name}:\n{exc}")

    # ----- views and layers -----------------------------------------------------------------

    def select_tool(self, name):
        """Return to the drawing and reveal the selected layer. Pin uses only visible metals."""
        if self.worker:
            return
        self.tool_actions[name].setChecked(True)
        hidden = name in self.filters["sticks"]
        if hidden:
            self.filters["sticks"].remove(name)
        if self.mode != "sticks" or hidden:
            self.switch("sticks", self.mode != "sticks", refresh=hidden)
        self.canvas.set_tool(name)
        self.canvas.setFocus()
        self.statusBar().showMessage(HINTS.get(name, "Click two grid points, or drag. Esc cancels."))

    def switch(self, mode, fit=True, refresh=False):
        """Render the requested view using its own hidden layers. Keep the zoom when fit is false."""
        if mode == "layout" and not self.result:
            return
        refresh = refresh or self.mode != mode or not self.layer_list.count()
        self.mode = mode
        self.canvas.layer_filter = self.filters[mode]
        with QSignalBlocker(self.tabs):
            self.tabs.setCurrentIndex(1 if mode == "layout" else 0)
        if mode == "layout":
            self.coords.clear()
            self.canvas.render_layout(self.result.geometry, fit)
            self.statusBar().showMessage("Hover over a shape to see its layer and net.", 5000)
        else:
            self.canvas.render_sticks(self.project, fit)
        if refresh:
            self.refresh_layers()

    def refresh_layers(self):
        names = list(LAYER_NAMES) if self.mode == "sticks" else MASK_LAYERS
        with QSignalBlocker(self.layer_list):
            self.layer_list.clear()
            for layer in names:
                item = QListWidgetItem(swatch(layer), MASK_NAMES.get(layer, LAYER_NAMES.get(layer, layer)))
                item.setData(Qt.ItemDataRole.UserRole, layer)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Unchecked if layer in self.filters[self.mode]
                                   else Qt.CheckState.Checked)
                self.layer_list.addItem(item)

    def layer_toggled(self, item):
        layer = item.data(Qt.ItemDataRole.UserRole)
        hidden = self.filters[self.mode]
        if item.checkState() == Qt.CheckState.Checked:
            hidden.discard(layer)
        else:
            hidden.add(layer)
        if self.mode == "layout":
            self.canvas.render_layout(self.result.geometry, False)
        else:
            self.canvas.render_sticks(self.project, False)

    def set_layout_available(self, available):
        self.act_layout.setEnabled(available)
        self.act_export.setEnabled(available)
        self.tabs.setTabEnabled(1, available)
        self.tabs.setTabToolTip(1, "" if available else "Generate a layout first (Ctrl+G)")

    def invalidate(self, *, redraw=False, fit=False):
        """Discard stale results and highlights. Return to sticks before disabling the layout tab."""
        self.result = None
        redraw = redraw or self.mode == "layout" or bool(self.canvas.problem_ids)
        self.canvas.problem_ids.clear()
        if redraw:
            self.switch("sticks", fit)
        self.set_layout_available(False)
        self.metrics_box.hide()
        self.notify("Ready", "Check the drawing with Ctrl+Enter or generate a layout with Ctrl+G.")

    def sync_netlist(self):
        self.document.follow_netlist(self.netlist.circuit, self.netlist.source_name)
        self.show_supplies()

    def schematic_edited(self):
        self.sync_netlist()
        self.changed(redraw=False)

    # ----- editing --------------------------------------------------------------------------

    def changed(self, redraw=True):
        """Finish a document edit. Solver option changes only invalidate the generated result."""
        self.document.dirty = True
        self.invalidate(redraw=redraw)
        self.set_titles()

    def add_stick(self, layer, a, b):
        if self.worker:
            return
        self.document.stash()
        self.project["sticks"].append({"id": "s_" + uuid.uuid4().hex[:12], "layer": layer, "a": list(a), "b": list(b)})
        self.changed()

    def add_point(self, tool, pos):
        """Resolve a pin or cut before recording history so cancellation leaves no undo step."""
        if self.worker:
            return
        if tool == "pin":
            layers = sorted({s["layer"] for s in self.project["sticks"]
                             if s["layer"] in METALS and s["layer"] not in self.filters["sticks"]
                             and tuple(pos) in points(s)})
            if not layers:
                self.statusBar().showMessage("Place a pin on a visible metal stick.", 3500)
                return
            layer = layers[0]
            if len(layers) > 1:
                choice, ok = QInputDialog.getItem(self, "Pin", "Layer", [metal.capitalize() for metal in layers], 0, False)
                if not ok:
                    return
                layer = choice.lower()
            ports = self.netlist.unused_ports(self.project["pins"])
            if ports:
                name, ok = QInputDialog.getItem(self, "Pin", "Port name", ports, 0, True)
            else:
                name, ok = QInputDialog.getText(self, "Pin", "Port name")
            if not ok:
                return
            try:
                name = valid_name(name.strip(), "pin")
            except DesignError as exc:
                QMessageBox.warning(self, "Pin", str(exc))
                return
            key = "pins"
            entity = {"id": "p_" + uuid.uuid4().hex[:12], "at": list(pos), "name": name,
                      "layer": layer}
        else:
            key = "cuts"
            if any(x["kind"] == tool and tuple(x["at"]) == pos for x in self.project[key]):
                self.statusBar().showMessage("There is already a cut here.", 2500)
                return
            entity = {"id": "c_" + uuid.uuid4().hex[:12], "at": list(pos), "kind": tool}
        self.document.stash()
        self.project[key].append(entity)
        self.changed()

    def select_entity(self, ident):
        self.canvas.selected = ident
        self.canvas.render_sticks(self.project, False)

    def find_entity(self, ident):
        for kind in ["pins", "cuts", "sticks"]:
            for index, e in enumerate(self.project[kind]):
                if e["id"] == ident:
                    return kind, index, e
        return None

    def delete_entity(self, ident):
        if self.worker:
            return
        target = self.find_entity(ident)
        if target:
            k, i, _ = target
            self.document.stash()
            del self.project[k][i]
            self.canvas.selected = ""
            self.changed()

    def move_entity(self, ident, dx, dy):
        """Apply a relative grid offset to all endpoints or reject the entire move."""
        if self.worker:
            return
        target = self.find_entity(ident)
        if not target:
            return
        kind, _, entry = target
        keys = ["a", "b"] if kind == "sticks" else ["at"]
        moved = {k: [entry[k][0] + dx, entry[k][1] + dy] for k in keys}
        if any(abs(v) > 200 for p in moved.values() for v in p):
            return
        self.document.stash()
        entry.update(moved)
        self.changed()

    def show_supplies(self):
        self.netlist.power.setText(self.project["supplies"]["power"])
        self.netlist.ground.setText(self.project["supplies"]["ground"])

    def restore_history(self, redo=False):
        if not self.worker and self.document.undo(redo):
            self.show_supplies()
            self.canvas.selected = ""
            self.changed()

    def undo(self):
        self.restore_history()

    def redo(self):
        self.restore_history(redo=True)

    def update_supplies(self):
        if self.worker:
            return
        names = {"power": self.netlist.power.text().strip(), "ground": self.netlist.ground.text().strip()}
        if self.document.set_supplies(names):
            self.show_supplies()
            self.changed(redraw=False)

    # ----- check, generate, export ----------------------------------------------------------

    def check_circuit(self):
        """Run the quick electrical comparison on the current text without starting a worker."""
        if self.worker:
            return False
        self.update_supplies()
        try:
            _, expected, _ = check(self.project, self.netlist.editor.toPlainText(), self.netlist.top)
        except DesignError as exc:
            self.show_problem(str(exc), exc.entities)
            return False
        if self.canvas.problem_ids:
            self.canvas.problem_ids.clear()
            if self.mode == "sticks":
                self.canvas.render_sticks(self.project, False)
        summary = []
        for kind in ("nmos", "pmos"):
            ds = [d for d in expected.devices if d.kind == kind]
            sizes = ", ".join(sorted({f"{float(d.w):g}/{float(d.l):g}" for d in ds}))
            summary.append(f"{len(ds)} {kind.upper()}, W/L {sizes} nm")
        self.notify(f"Drawing matches {expected.name}", "\n".join(summary), "ok")
        return True

    def show_problem(self, detail, entities, title="Check failed"):
        """Use project IDs supplied by DesignError to highlight the affected objects."""
        self.canvas.problem_ids = set(entities)
        self.switch("sticks", False)
        self.notify(title, detail + ("\nThe objects involved are highlighted." if entities else ""), "error")

    def generate(self):
        """Freeze inputs for one asynchronous solve. The engine includes the full circuit check."""
        if self.worker:
            return
        self.update_supplies()
        try:
            opts = self.options.options()
        except DesignError as exc:
            self.show_problem(str(exc), exc.entities, "Invalid options")
            return
        self.invalidate()
        self.worker = Worker(deepcopy(self.project), self.netlist.editor.toPlainText(), self.netlist.top, opts)
        self.worker.notice.connect(lambda status: self.notify("Generating…", status, "busy"))
        self.worker.complete.connect(self.show_result)
        self.worker.error.connect(lambda title, detail, entities: self.show_problem(detail, entities, title))
        self.worker.finished.connect(self.finished)
        self.busy_state(True)
        self.notify("Generating…", "Building the constraint model.", "busy")
        self.worker.start()

    def busy_state(self, busy):
        self.canvas.busy = busy
        for w in (self.act_new, self.act_open, self.act_import, self.act_check, self.act_generate,
                  *self.tool_actions.values()):
            w.setEnabled(not busy)
        self.netlist.setEnabled(not busy)
        self.options.setEnabled(not busy)
        self.act_stop.setVisible(busy)
        self.act_stop.setEnabled(busy)
        self.busy.setVisible(busy)
        self.set_titles()

    def cancel(self):
        if self.worker:
            self.worker.cancelled.set()
            self.act_stop.setEnabled(False)
            self.notify("Stopping…", "A layout that already passed verification is kept.", "busy")

    def finished(self):
        """Release the worker on the GUI thread, then resume a deferred window close."""
        w = self.worker
        self.worker = None
        if w:
            w.deleteLater()
        self.busy_state(False)
        if self.close_pending:
            self.close_pending = False
            self.close()

    def show_result(self, result):
        """Enable preview and export only when the returned Build contains verified geometry."""
        r = result.report
        if not r["verified"]:
            self.notify("No layout found", failure_reason(r), "error")
            return
        self.result = result
        self.set_layout_available(True)
        self.switch("layout", True)
        self.notify("Layout generated", "Save the SKILL script with Ctrl+E.", "ok")
        self.show_metrics(r)

    def export(self):
        """Save a SKILL procedure. Renaming the file leaves the target cell name intact."""
        if self.result is None or self.worker:
            return
        cell = self.result.report.get("schematic_subcircuit") or self.project["name"]
        if not CELL_NAME.fullmatch(cell):
            cell = self.project["name"]
        folder = self.document.netlist_dir or self.folder()
        dialog = QFileDialog(self, "Export SKILL", str(folder / f"{cell}.il"), "SKILL scripts (*.il)")
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setDefaultSuffix("il")
        dialog.finished.connect(dialog.deleteLater)
        if not dialog.exec():
            return

        path = Path(dialog.selectedFiles()[0])
        if path.suffix.lower() != ".il":
            QMessageBox.warning(self, "Export SKILL", "Choose a filename ending in .il.")
            return
        try:
            self.result.export(skill=path, cell=cell)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Export SKILL", f"Export failed:\n{exc}")
            return
        self.remember_folder(path)
        self.notify("SKILL script saved", str(path), "ok")

    # ----- help and window ------------------------------------------------------------------

    def show_shortcuts(self):
        rows = "".join(f"<tr><td><b>{s}</b></td><td>{tip}</td></tr>" for _, _, tip, s in TOOLS)
        rows += ("<tr><td><b>Esc</b></td><td>Cancel the stick being drawn</td></tr>"
                 "<tr><td><b>Delete</b></td><td>Remove the selected object</td></tr>"
                 "<tr><td><b>F</b></td><td>Fit to window</td></tr>"
                 "<tr><td><b>Wheel</b></td><td>Zoom</td></tr>"
                 "<tr><td><b>Middle drag, Shift+Wheel</b></td><td>Pan</td></tr>"
                 "<tr><td><b>Ctrl+Enter</b></td><td>Check</td></tr>"
                 "<tr><td><b>Ctrl+G</b></td><td>Generate</td></tr>"
                 "<tr><td><b>Ctrl+E</b></td><td>Export</td></tr>")
        QMessageBox.information(self, "Keyboard Shortcuts",
                                f"<table cellspacing='4'>{rows}</table><p>Drawing keys work while the canvas has focus.</p>")

    def show_about(self):
        from . import __version__
        QMessageBox.about(self, "About stick2layout",
                          f"<p><b>stick2layout {__version__}</b></p>"
                          "<p>Draws two-row CMOS stick diagrams, checks them against a CDL netlist and "
                          "generates FreePDK45 layouts that pass DRC and device extraction in KLayout.</p>"
                          "<p>© 2026 stick2layout contributors. You may modify and redistribute this "
                          'program under the <a href="https://www.gnu.org/licenses/gpl-3.0.html">'
                          "GNU GPL v3</a>. It comes without warranty.</p>")

    def closeEvent(self, event):
        """Wait for cancellation before closing so Qt never destroys a running thread."""
        if self.worker:
            self.close_pending = True
            self.cancel()
            event.ignore()
        elif self.keep_changes():
            settings = QSettings()
            settings.setValue("geometry", self.saveGeometry())
            settings.setValue("window_state", self.saveState())
            event.accept()
        else:
            event.ignore()


def run(project=None, schematic=None, top=None, sample=None):
    """Start the desktop editor and give Qt control until the window closes."""
    app = QApplication.instance() or QApplication(["stick2layout"])
    app.setApplicationName("stick2layout")
    app.setOrganizationName("stick2layout")
    app.setApplicationDisplayName("stick2layout")
    w = Window(project, schematic, top, sample)
    w.show()
    return app.exec()
