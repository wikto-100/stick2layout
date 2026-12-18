# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""A zoomable graphics view for stick drawing and verified mask geometry."""
import math

from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen, QTransform
from PyQt6.QtWidgets import QGraphicsScene, QGraphicsView

UNIT = 38
COLORS = {
    "ndiff": "#55d9a2", "pdiff": "#faac6e", "poly": "#ef7a91",
    "metal1": "#5bc6f9", "metal2": "#aa91f0", "contact": "#dfe7ef",
    "via1": "#f8cf78", "active": "#55d9a2", "pwell": "#5b91cc",
    "nwell": "#cc9c58", "vtg": "#9386bd", "nimplant": "#83cba0", "pimplant": "#e9ab89",
}
LAYER_NAMES = {
    "ndiff":"NMOS diffusion", "pdiff":"PMOS diffusion", "poly":"Poly",
    "metal1":"Metal1", "metal2":"Metal2", "contact":"Contact", "via1":"Via1",
}
MASK_LAYERS = ["nwell","pwell","vtg","nimplant","pimplant","active","poly","metal1","metal2","contact","via1"]
MASK_NAMES = {"nwell":"N-well", "pwell":"P-well", "vtg":"VTG", "nimplant":"N-implant", "pimplant":"P-implant",
              "active":"Active"}
BACKGROUND = "#1b1d21"
GRID = "#3a3e45"
# Mask display, close to the usual EDA look: (fill alpha, Qt fill pattern, dashed outline).
MASK_STYLE = {
    "nwell": (0, None, True), "pwell": (0, None, True), "vtg": (0, None, True),
    "nimplant": (0, None, True), "pimplant": (0, None, True),
    "active": (70, Qt.BrushStyle.Dense4Pattern, False),
    "poly": (150, Qt.BrushStyle.SolidPattern, False),
    "metal1": (200, Qt.BrushStyle.FDiagPattern, False),
    "metal2": (200, Qt.BrushStyle.BDiagPattern, False),
    "contact": (255, None, False), "via1": (255, None, False),
}


def color(name, alpha=255):
    c = QColor(COLORS[name])
    c.setAlpha(alpha)
    return c


def world(pt):
    """Map a drawing grid point to the scene. Qt's vertical axis points down."""
    return QPointF(pt[0] * UNIT, -pt[1] * UNIT)


class Canvas(QGraphicsView):
    """Translate pointer gestures into edit requests and draw the resulting document.

    The window owns edits and history. Scene items are disposable, so selection and errors refer to
    stable project IDs. The generated layout is read-only.
    """

    add_stick = pyqtSignal(str, object, object)
    add_point = pyqtSignal(str, object)
    remove_item = pyqtSignal(str)
    move_item = pyqtSignal(str, int, int)
    selection = pyqtSignal(str)
    pointer = pyqtSignal(int, int)
    scale_changed = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.setObjectName("editorCanvas")
        self.setScene(QGraphicsScene(self))
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.tool = "select"
        self.layer_filter = set()
        self.mode = "sticks"
        self.anchor = None
        self.drag_origin = None
        self.selected = ""
        self.problem_ids = set()
        self.preview = None
        self.placed = False
        self.middle = None
        self.busy = False
        self.last_rect = QRectF(-240, -410, 1060, 770)
        self.once = False
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def set_tool(self, name):
        self.tool = name
        self.cancel()
        self.setCursor(Qt.CursorShape.ArrowCursor if name == "select" else Qt.CursorShape.CrossCursor)

    def cancel(self):
        """Drop an unfinished gesture without changing the document."""
        self.anchor = None
        self.drag_origin = None
        if self.preview is not None:
            self.scene().removeItem(self.preview)
            self.preview = None

    def fit(self):
        self.fitInView(self.last_rect, Qt.AspectRatioMode.KeepAspectRatio)
        self.update_scale()

    def update_scale(self):
        v = self.transform().m11()
        self.scale_changed.emit(f"{v*100:.0f}%" if self.mode == "sticks" else f"{100/v:.0f} nm / 100 px")

    def drawBackground(self, painter, rect):
        painter.fillRect(rect, QColor(BACKGROUND))
        step = UNIT if self.mode == "sticks" else 25
        if self.transform().m11() * step < 12:
            step *= 4
        if self.transform().m11() * step < 8:
            return
        left = math.floor(rect.left()/step)*step
        top = math.floor(rect.top()/step)*step
        painter.setPen(QPen(QColor(GRID), 0))
        for x in range(left, math.ceil(rect.right()) + 1, step):
            for y in range(top, math.ceil(rect.bottom()) + 1, step):
                painter.drawPoint(QPointF(x,y))

    def text(self, value, pt, col, size=13, bold=False, fixed=False):
        """Scene text. fixed=True keeps a constant on-screen size, anchored at pt."""
        font = QFont()
        font.setPointSizeF(size * 0.75)
        font.setBold(bold)
        item = self.scene().addSimpleText(value, font)
        if fixed:
            item.setFlag(item.GraphicsItemFlag.ItemIgnoresTransformations)
        item.setBrush(QBrush(QColor(col)))
        item.setPos(pt)
        return item

    def tag(self, item, ident):
        """Associate a scene item with its drawing ID for hit testing after each redraw."""
        item.setData(0, ident)
        return item

    def render_sticks(self, project, fit=False):
        """Rebuild visible sticks, cuts and pins from the project, preserving the view unless fitted."""
        self.cancel()
        self.mode = "sticks"
        self.scene().clear()
        for stick in project["sticks"]:
            layer, ident = stick["layer"], stick["id"]
            if layer in self.layer_filter:
                continue
            a, b = world(stick["a"]), world(stick["b"])
            width = 12 if layer in ("ndiff", "pdiff") else 7
            if ident == self.selected or ident in self.problem_ids:
                self.scene().addLine(a.x(),a.y(),b.x(),b.y(),QPen(QColor("#ffb86b"),width+8))
            pen = QPen(color(layer), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            self.tag(self.scene().addLine(a.x(),a.y(),b.x(),b.y(),pen), ident)
        for obj in project["cuts"]:
            layer, ident = obj["kind"], obj["id"]
            if layer in self.layer_filter:
                continue
            p = world(obj["at"])
            border = QColor("#ffb86b") if ident == self.selected or ident in self.problem_ids else color(layer)
            pen = QPen(border, 2.8)
            offset = 8.5 if layer == "contact" else 11
            self.tag(self.scene().addRect(QRectF(p.x()-offset,p.y()-offset,2*offset,2*offset),
                                          pen, QBrush(QColor(BACKGROUND) if layer == "contact" else Qt.BrushStyle.NoBrush)), ident)
            if layer == "via1":
                self.tag(self.scene().addLine(p.x()-8,p.y()+8,p.x()+8,p.y()-8,pen), ident)
        for obj in project["pins"]:
            if obj["layer"] in self.layer_filter:
                continue
            p = world(obj["at"])
            ident = obj["id"]
            pin_color = "#ffc180" if ident == self.selected or ident in self.problem_ids else "#eef8ff"
            self.tag(self.scene().addEllipse(p.x()-4,p.y()-4,8,8,QPen(QColor(pin_color),2),
                                             QBrush(QColor(BACKGROUND))), ident)
            self.tag(self.text(obj["name"], p+QPointF(9,-24), pin_color, 13, True), ident)
        real = self.scene().itemsBoundingRect().adjusted(-54,-53,67,50)
        self.last_rect = real if project["sticks"] else QRectF(-146,-412,925,735)
        scene_space = self.last_rect.adjusted(-230,-200,230,200)
        self.scene().setSceneRect(scene_space)
        if fit or not self.once:
            self.fit()
            self.once = True
        self.viewport().update()

    def render_layout(self, geo, fit=False):
        """Render mask loops and holes relative to the upper left cell corner in nanometres."""
        self.cancel()
        self.mode = "layout"
        self.scene().clear()
        x0,y0,x1,y1=geo.bounds
        point = lambda x,y: QPointF((x-x0)/2, (y1-y)/2)  # 1 scene unit = 1 nm
        for layer in MASK_LAYERS:
            if layer in self.layer_filter:
                continue
            alpha, pattern, dashed = MASK_STYLE[layer]
            for mask in (m for m in geo.masks if m["layer"] == layer):
                path = QPainterPath()
                path.setFillRule(Qt.FillRule.OddEvenFill)
                for loop in [mask["points"], *mask["holes"]]:
                    path.moveTo(point(*loop[0]))
                    for p in loop[1:]:
                        path.lineTo(point(*p))
                    path.closeSubpath()
                pen = QPen(color(layer), 0, Qt.PenStyle.DashLine if dashed else Qt.PenStyle.SolidLine)
                pen.setCosmetic(True)
                if layer == "contact":
                    brush = QBrush(QColor(BACKGROUND))
                    pen.setColor(QColor("#e8e8e8"))
                elif pattern is None:
                    brush = QBrush(Qt.BrushStyle.NoBrush)
                else:
                    brush = QBrush(color(layer, alpha), pattern)
                    brush.setTransform(QTransform())
                item = self.scene().addPath(path,pen,brush)
                name = MASK_NAMES.get(layer, LAYER_NAMES.get(layer, layer))
                item.setToolTip(f"{name}: {mask['net']}" if mask["net"] else name)
                if layer in ("contact", "via1"):  # cut symbol: box with a cross
                    bb = path.boundingRect()
                    self.scene().addLine(bb.left(),bb.bottom(),bb.right(),bb.top(),pen)
                    self.scene().addLine(bb.left(),bb.top(),bb.right(),bb.bottom(),pen)
        w,h=(x1-x0)/2,(y1-y0)/2
        limits_pen = QPen(QColor("#8a9099"),0)
        self.scene().addLine(0,-29,w,-29,limits_pen)
        self.scene().addLine(0,-37,0,-21,limits_pen)
        self.scene().addLine(w,-37,w,-21,limits_pen)
        self.text(f"{w:g} nm", QPointF(w/2-22,-50), "#c8ccd2", 12, fixed=True)
        self.scene().addLine(w+29,0,w+29,h,limits_pen)
        self.scene().addLine(w+21,0,w+37,0,limits_pen)
        self.scene().addLine(w+21,h,w+37,h,limits_pen)
        self.text(f"{h:g} nm", QPointF(w+40,h/2-8), "#c8ccd2", 12, fixed=True)
        for name,(x,y) in geo.pins.items():
            label = self.text(name,point(x,y)+QPointF(4,-4),"#ffffff",13,True,fixed=True)
            label.setZValue(3)
        self.last_rect = QRectF(-68,-86,w+188,h+133)
        self.scene().setSceneRect(self.last_rect.adjusted(-190,-190,190,190))
        if fit:
            self.fit()
        self.viewport().update()

    def gridpos(self, event):
        """Undo the view transform, snap to the drawing grid and clamp to the file format limits."""
        p = self.mapToScene(event.position().toPoint())
        return (max(-200,min(200,round(p.x()/UNIT))), max(-200,min(200,round(-p.y()/UNIT))))

    def object_at(self, event):
        for item in self.items(event.position().toPoint()):
            ident = item.data(0)
            if ident:
                return ident
        return ""

    def snapped(self, pos):
        """Constrain a stick to the dominant axis. Diffusion always runs horizontally."""
        dx,dy=pos[0]-self.anchor[0],pos[1]-self.anchor[1]
        if self.tool in ("ndiff","pdiff") or abs(dx) >= abs(dy):
            return pos[0],self.anchor[1]
        return self.anchor[0],pos[1]

    def render_preview(self, pos):
        if self.preview is not None:
            self.scene().removeItem(self.preview)
        a,b = world(self.anchor),world(self.snapped(pos))
        self.preview = self.scene().addLine(a.x(),a.y(),b.x(),b.y(),
                                           QPen(color(self.tool,160),4,Qt.PenStyle.DashLine))

    def draw_to(self, pos):
        a,b=self.anchor,self.snapped(pos)
        self.cancel()
        if a != b:
            self.add_stick.emit(self.tool,a,b)

    def mousePressEvent(self, event):
        """Start selection, place a point or handle either click of a two-click stick."""
        if event.button() == Qt.MouseButton.MiddleButton:
            self.middle = event.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if event.button() != Qt.MouseButton.LeftButton or self.mode != "sticks" or self.busy:
            super().mousePressEvent(event)
            return
        self.setFocus()
        pos=self.gridpos(event)
        self.placed = False
        if self.tool in ("select","erase"):
            ident = self.object_at(event)
            if self.tool == "erase" and ident:
                self.remove_item.emit(ident)
            elif self.tool == "select":
                self.selection.emit(ident)
                if ident:
                    self.drag_origin = pos
        elif self.tool in ("contact","via1","pin"):
            self.add_point.emit(self.tool,pos)
        elif self.anchor is not None:
            self.draw_to(pos)
            self.placed = True
        else:
            self.anchor=pos
            self.render_preview(pos)

    def mouseMoveEvent(self, event):
        if self.middle is not None:
            p = event.position().toPoint()
            d = p-self.middle
            self.middle = p
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value()-d.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value()-d.y())
            return
        if self.mode == "sticks":
            pos=self.gridpos(event)
            self.pointer.emit(*pos)
            if self.anchor is not None:
                self.render_preview(pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        """Commit a move or drag once. A second click already committed the stick on press."""
        if event.button() == Qt.MouseButton.MiddleButton:
            self.middle = None
            self.setCursor(Qt.CursorShape.ArrowCursor if self.tool == "select" else Qt.CursorShape.CrossCursor)
            return
        if event.button() == Qt.MouseButton.LeftButton and self.mode == "sticks" and not self.busy:
            pos = self.gridpos(event)
            if self.drag_origin is not None and self.selected:
                x,y = self.drag_origin
                self.drag_origin=None
                if pos != (x,y):
                    self.move_item.emit(self.selected,pos[0]-x,pos[1]-y)
            if self.anchor is not None and not self.placed and pos != self.anchor:
                self.draw_to(pos)
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        """Wheel zooms (one notch = 1.24x, touchpads in proportion); Shift+wheel and sideways scrolling pan."""
        d = event.angleDelta()
        sideways = d.x() if d.x() and not d.y() else 0
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            sideways = d.y() or d.x()  # some platforms already turn Shift+wheel into a horizontal delta
        if sideways:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - sideways // 2)
        elif d.y():
            magnitude = 1.24 ** (d.y() / 120)
            z = self.transform().m11() * magnitude
            if 0.06 <= z <= 18:
                self.scale(magnitude, magnitude)
                self.update_scale()
        event.accept()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.cancel()
        elif event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and self.selected and self.mode=="sticks" and not self.busy:
            self.remove_item.emit(self.selected)
        else:
            super().keyPressEvent(event)
