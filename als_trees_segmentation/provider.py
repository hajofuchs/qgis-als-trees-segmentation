import os

from qgis.core import QgsProcessingProvider
from qgis.PyQt.QtGui import QIcon

from .algorithm import TreeSegmentationAlgorithm


class AlsTreesSegmentationProvider(QgsProcessingProvider):
    def id(self):
        return "alstreessegmentation"

    def name(self):
        return "ALS trees segmentation"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.svg"))

    def loadAlgorithms(self):
        self.addAlgorithm(TreeSegmentationAlgorithm())
