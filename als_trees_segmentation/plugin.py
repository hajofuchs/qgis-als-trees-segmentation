import os

from qgis.core import Qgis, QgsApplication
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QApplication, QMessageBox, QPushButton

from . import pylasr_installer
from .provider import AlsTreesSegmentationProvider

MENU = "&ALS Trees Segmentation"
ALGORITHM_ID = "alstreessegmentation:treesegmentation"


class AlsTreesSegmentationPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.provider = None
        self.actions = []

    def initProcessing(self):
        self.provider = AlsTreesSegmentationProvider()
        QgsApplication.processingRegistry().addProvider(self.provider)

    def initGui(self):
        self.initProcessing()
        icon = QIcon(os.path.join(os.path.dirname(__file__), "icon.svg"))
        run = QAction(icon, "ALS tree segmentation…", self.iface.mainWindow())
        run.triggered.connect(self.open_algorithm)
        install = QAction("Install / update pylasr…", self.iface.mainWindow())
        install.triggered.connect(self.install_pylasr)
        for action in (run, install):
            self.iface.addPluginToMenu(MENU, action)
        self.iface.addToolBarIcon(run)
        self.actions = [run, install]

        try:
            available = pylasr_installer.load_pylasr() is not None
        except pylasr_installer.PylasrInstallError as e:
            self.iface.messageBar().pushMessage("ALS Trees Segmentation", str(e), Qgis.Warning, 0)
            return
        if not available:
            self._show_install_hint()

    def unload(self):
        for action in self.actions:
            self.iface.removePluginMenu(MENU, action)
            self.iface.removeToolBarIcon(action)
        self.actions = []
        if self.provider is not None:
            QgsApplication.processingRegistry().removeProvider(self.provider)
            self.provider = None

    def _show_install_hint(self):
        bar = self.iface.messageBar()
        widget = bar.createMessage("ALS Trees Segmentation", "pylasr (lasR) is not installed yet.")
        button = QPushButton("Install pylasr…", widget)
        button.clicked.connect(lambda: (bar.popWidget(widget), self.install_pylasr()))
        widget.layout().addWidget(button)
        bar.pushWidget(widget, Qgis.Info)

    def open_algorithm(self):
        import processing
        processing.execAlgorithmDialog(ALGORITHM_ID, {})

    def install_pylasr(self):
        parent = self.iface.mainWindow()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            wheel = pylasr_installer.select_wheel(pylasr_installer.fetch_manifest())
        except Exception as e:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(parent, "Install pylasr", str(e))
            return
        QApplication.restoreOverrideCursor()

        installed = pylasr_installer.installed_versions()
        folder = pylasr_installer.PREFIX + wheel["pylasr_version"]
        if folder in installed:
            QMessageBox.information(parent, "Install pylasr",
                                    f"pylasr {wheel['pylasr_version']} is already installed.")
            return

        answer = QMessageBox.question(
            parent, "Install pylasr",
            "The tree segmentation uses lasR (pylasr), a compiled library that is downloaded once:\n\n"
            f"{wheel['file']} ({wheel['size'] / 1e6:.1f} MB)\n"
            f"from {wheel['url']}\n\n"
            f"It is verified (SHA256) and installed into\n{pylasr_installer.dependencies_dir()}\n\n"
            "Download and install now?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if answer != QMessageBox.Yes:
            return

        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            folder = pylasr_installer.install(wheel)
            module, restart = pylasr_installer.activate(folder)
        except Exception as e:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(parent, "Install pylasr", str(e))
            return
        QApplication.restoreOverrideCursor()
        if restart:
            message = f"pylasr {wheel['pylasr_version']} is installed. Restart QGIS to use it."
        else:
            message = f"pylasr {module.__version__} is installed and ready."
        self.iface.messageBar().pushMessage("ALS Trees Segmentation", message, Qgis.Success, 10)
