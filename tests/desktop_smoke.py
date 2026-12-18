# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Exercise the desktop drawing and export flow with Qt's offscreen renderer."""
import os
from pathlib import Path
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
import tempfile
os.environ["XDG_CONFIG_HOME"]=tempfile.mkdtemp(prefix="s2l-config-")  # keep QSettings out of ~/.config

from stick2layout.runtime import prepare
prepare()
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication
from stick2layout.app import Window
from stick2layout.canvas import world
from stick2layout.design import load_project
from stick2layout.__main__ import main

out=Path(sys.argv[1]) if len(sys.argv)>1 else Path(tempfile.mkdtemp(prefix="s2l-smoke-"))
out.mkdir(parents=True,exist_ok=True)
app=QApplication(["stick2layout smoke test"])
window=Window(sample="NAND2")
window.show()
QTest.qWait(170)
assert window.check_circuit()
app.processEvents()
assert window.grab().save(str(out/"stick2layout-editor.png"))

# Place a real Metal1 stick with mouse clicks and use the UI's undo button.
rows=len(window.project["sticks"])
window.tool_actions["metal1"].trigger()
for xy in [(0,2),(2,2)]:
    QTest.mouseClick(window.canvas.viewport(),Qt.MouseButton.LeftButton,
                     pos=window.canvas.mapFromScene(world(xy)))
assert len(window.project["sticks"])==rows+1,window.project["sticks"][-1]
window.act_undo.trigger()
assert len(window.project["sticks"])==rows

saved=out/"NAND2.stick.json"
assert window.write_project(saved)
assert "NAND2" in load_project(saved)["schematic"]["text"]
assert main(["check",str(saved)])==0

window.act_generate.trigger()
deadline=time.monotonic()+45
while window.worker is not None and time.monotonic()<deadline:
    QTest.qWait(30)
assert window.worker is None
assert window.result and window.result.report["verified"],window.message.text()
assert window.mode=="layout"
assert window.grab().save(str(out/"stick2layout-layout.png"))
# Exercise the save dialog in a fresh directory, even on repeated smoke runs.
with tempfile.TemporaryDirectory() as work:
    window.document.netlist_dir = Path(work)
    app.clipboard().setText("original")
    QTimer.singleShot(0, lambda: app.activeModalWidget().accept())
    window.act_export.trigger()
    assert app.clipboard().text() == "original"
    script = Path(work) / "NAND2.il"
    assert list(Path(work).iterdir()) == [script]
    text = script.read_text()
    assert "procedure(s2lCreate_NAND2" in text
    assert text.count("dbCreatePin(") == 5
    assert "dbSave(cv)" in text
    (out / script.name).write_text(text)
window.options.preset.setCurrentText("Nangate")
window.act_generate.trigger()
deadline=time.monotonic()+60
while window.worker is not None and time.monotonic()<deadline:
    QTest.qWait(30)
r=window.result.report
assert r["verified"] and r["row_cell"] and r["height_nm"]==1400 and r["nwell_y_nm"]==590,r
assert "on the edges" in window.metric_labels["Routing"].text()
window.document.dirty=False
window.close()
print("Desktop smoke: drew and undid a stick, saved a project with its schematic, ran the optimizer, rendered masks, "
      "exported the SKILL script, and generated a Nangate-row cell.")
