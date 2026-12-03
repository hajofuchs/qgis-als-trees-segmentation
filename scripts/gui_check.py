"""Loads the plugin in the QGIS desktop application, opens the dialog, runs the algorithm and saves
screenshots to docs/. Started by scripts/gui_check.bat with a temporary QGIS profile:

  qgis-ltr.bat --profiles-path <tmp> --nologo --noplugins --code scripts\\gui_check.py

Paths come from environment variables because QGIS runs this file without arguments:
ALS_REPO (repository), ALS_EXTDATA (lasR example data), ALS_OUT (output folder), ALS_LOG (log file),
optionally ALS_TEST_WHEEL (local pylasr wheel instead of the pinned release).
"""

import os
import sys
import traceback

from qgis.core import QgsApplication, QgsProject
from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtWidgets import QApplication
from qgis.utils import iface

REPO = os.environ["ALS_REPO"]
LOG = os.environ["ALS_LOG"]
DOCS = os.path.join(REPO, "docs")
lines = []
state = {}


def log(message):
    lines.append(str(message))
    with open(LOG, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def wait_events(ms):
    from qgis.PyQt.QtCore import QEventLoop
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec_() if hasattr(loop, "exec_") else loop.exec()


def step_load_plugin():
    sys.path.insert(0, REPO)
    import als_trees_segmentation
    plugin = als_trees_segmentation.classFactory(iface)
    plugin.initGui()
    state["plugin"] = plugin
    iface.mainWindow().resize(1400, 900)
    wait_events(1500)
    bar_texts = [w.text() if hasattr(w, "text") else "" for w in iface.messageBar().items()]
    log(f"message bar: {bar_texts}")
    iface.mainWindow().grab().save(os.path.join(DOCS, "install_hint.png"))
    menu = [a.text() for a in iface.pluginMenu().actions()]
    log(f"plugin menu: {menu}")


def step_install():
    from als_trees_segmentation import pylasr_installer as inst
    wheel_file = os.environ.get("ALS_TEST_WHEEL")
    if wheel_file:  # unreleased build: same install path, file:// URL
        import json
        from pathlib import Path
        with open(wheel_file + ".json", encoding="utf-8") as f:
            wheel = json.load(f)
        wheel["url"] = Path(wheel_file).resolve().as_uri()
    else:
        wheel = inst.select_wheel(inst.fetch_manifest())
    module, restart = inst.activate(inst.install(wheel))
    log(f"pylasr {module.__version__} from {os.path.dirname(module.__file__)} restart={restart}")
    iface.messageBar().clearWidgets()


def params():
    return {"INPUT_FOLDER": state["input"], "OUTPUT_FOLDER": os.environ["ALS_OUT"]}


def step_input():
    """LAZ copy of lasR's example data as input folder."""
    import pylasr
    folder = os.path.join(os.path.dirname(os.environ["ALS_OUT"]), "input")
    os.makedirs(folder, exist_ok=True)
    p = pylasr.write_las(os.path.join(folder, "*.laz"))
    p.set_verbose(False)
    p.execute([os.path.join(os.environ["ALS_EXTDATA"], "MixedConifer.las")])
    state["input"] = folder


def step_dialog():
    import processing
    dlg = processing.createAlgorithmDialog("alstreessegmentation:treesegmentation", params())
    dlg.resize(1000, 1350)
    dlg.show()
    wait_events(1500)
    dlg.grab().save(os.path.join(DOCS, "dialog.png"))
    from qgis.PyQt.QtWidgets import QScrollArea
    for area in dlg.findChildren(QScrollArea):
        area.verticalScrollBar().setValue(area.verticalScrollBar().maximum())
    wait_events(500)
    dlg.grab().save(os.path.join(DOCS, "dialog_outputs.png"))
    log("dialog screenshots saved")
    dlg.close()


def step_run():
    import processing
    result = processing.runAndLoadResults("alstreessegmentation:treesegmentation", params())
    log(f"result keys: {sorted(result)}")
    log(f"output folder: {sorted(os.listdir(os.environ['ALS_OUT']))}")
    names = sorted(f"{layer.name()} ({type(layer.renderer()).__name__})"
                   for layer in QgsProject.instance().mapLayers().values())
    log(f"project layers: {names}")
    canvas = iface.mapCanvas()
    canvas.zoomToFullExtent()
    canvas.refreshAllLayers()
    wait_events(4000)
    iface.mainWindow().grab().save(os.path.join(DOCS, "result.png"))
    log("result screenshot saved")


def run():
    try:
        os.makedirs(DOCS, exist_ok=True)
        step_load_plugin()
        step_install()
        step_input()
        step_dialog()
        step_run()
        log("EXIT 0")
    except Exception:
        log(traceback.format_exc())
        log("EXIT 1")
    # Loaded by hand, so QGIS would not unload it at shutdown
    if "plugin" in state:
        state["plugin"].unload()
    # Normal exit like a user closing QGIS. QgsApplication.exit() with loaded layers crashes
    # QGIS 3.44 even without this plugin.
    QgsProject.instance().setDirty(False)
    iface.actionExit().trigger()

QTimer.singleShot(3000, run)
