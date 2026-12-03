import os

from qgis.core import (
    Qgis,
    QgsPalettedRasterRenderer,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingContext,
    QgsProcessingException,
    QgsProcessingLayerPostProcessorInterface,
    QgsProcessingOutputMultipleLayers,
    QgsProcessingOutputRasterLayer,
    QgsProcessingOutputVectorLayer,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterFile,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterNumber,
    QgsRandomColorRamp,
    QgsRasterRange,
)
from qgis.PyQt.QtCore import QCoreApplication
from qgis.PyQt.QtGui import QIcon

from . import pylasr_installer
from .segmentation import SegmentationParameters, collect_input_files, run_segmentation

# Enum names moved to Qgis.* in QGIS 3.36; keep older versions working
try:
    NUMBER_DOUBLE = Qgis.ProcessingNumberParameterType.Double
    NUMBER_INTEGER = Qgis.ProcessingNumberParameterType.Integer
    FILE_FOLDER = Qgis.ProcessingFileParameterBehavior.Folder
    SOURCE_FILE = Qgis.ProcessingSourceType.File
except AttributeError:
    NUMBER_DOUBLE = QgsProcessingParameterNumber.Double
    NUMBER_INTEGER = QgsProcessingParameterNumber.Integer
    FILE_FOLDER = QgsProcessingParameterFile.Folder
    SOURCE_FILE = QgsProcessing.TypeFile


def tr(text):
    return QCoreApplication.translate("AlsTreeSegmentation", text)


# Post-processors by output path; must outlive the algorithm instance
_POST_PROCESSORS = {}


class CrownsStyler(QgsProcessingLayerPostProcessorInterface):
    """Random colour per tree ID; 0 (no tree) transparent."""

    def postProcessLayer(self, layer, context, feedback):
        if not layer.isValid():
            return
        layer.dataProvider().setUserNoDataValue(1, [QgsRasterRange(0, 0)])
        classes = QgsPalettedRasterRenderer.classDataFromRaster(layer.dataProvider(), 1, QgsRandomColorRamp())
        layer.setRenderer(QgsPalettedRasterRenderer(layer.dataProvider(), 1, classes))
        layer.setOpacity(0.7)
        layer.triggerRepaint()


def number_parameter(name, description, number_type, decimals=2, **kwargs):
    parameter = QgsProcessingParameterNumber(name, description, number_type, **kwargs)
    if number_type == NUMBER_DOUBLE:
        parameter.setMetadata({"widget_wrapper": {"decimals": decimals}})
    return parameter


class TreeSegmentationAlgorithm(QgsProcessingAlgorithm):
    INPUT_FILES = "INPUT_FILES"
    INPUT_FOLDER = "INPUT_FOLDER"
    CLASSIFY_GROUND = "CLASSIFY_GROUND"
    CHM_RESOLUTION = "CHM_RESOLUTION"
    PIT_FILL = "PIT_FILL"
    WINDOW_SIZE = "WINDOW_SIZE"
    MIN_HEIGHT = "MIN_HEIGHT"
    TH_TREE = "TH_TREE"
    TH_SEED = "TH_SEED"
    TH_CR = "TH_CR"
    MAX_CROWN_WIDTH = "MAX_CROWN_WIDTH"
    WRITE_POINT_CLOUD = "WRITE_POINT_CLOUD"
    THREADS = "THREADS"
    OUTPUT_FOLDER = "OUTPUT_FOLDER"

    TREE_TOPS = "TREE_TOPS"
    CROWNS = "CROWNS"
    CHM = "CHM"
    SEGMENTED_POINT_CLOUDS = "SEGMENTED_POINT_CLOUDS"

    def createInstance(self):
        return TreeSegmentationAlgorithm()

    def name(self):
        return "treesegmentation"

    def displayName(self):
        return tr("ALS tree segmentation")

    def group(self):
        return ""

    def groupId(self):
        return ""

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.svg"))

    def shortHelpString(self):
        return tr(
            "Segments individual trees in airborne laser scanning point clouds (LAS/LAZ) with lasR.<br><br>"
            "<b>Workflow</b>: ground classification (CSF, optional) &rarr; height above ground from a TIN of the "
            "ground points &rarr; canopy height model (CHM, highest point per cell) &rarr; pit filling (optional) "
            "&rarr; tree tops (local maxima of the CHM) &rarr; crowns (region growing from the tree tops).<br><br>"
            "<b>Input</b>: LAS/LAZ files and/or a folder with LAS/LAZ files. Several files are processed as one "
            "data set (adjacent tiles, same CRS); the rasters and tree tops cover all files. Without CSF, the "
            "files must already contain ground points (class 2).<br><br>"
            "<b>Tree tops</b>: <i>window size</i> is the diameter of the moving window (m); a cell is a tree top "
            "if it is the highest in the window and at least <i>minimum height</i> above ground.<br><br>"
            "<b>Region growing</b> (Dalponte &amp; Coomes 2016): <i>th_tree</i> = minimum height of crown cells (m); "
            "a cell is added to a crown if its height is above <i>th_seed</i> &times; tree top height and above "
            "<i>th_cr</i> &times; mean crown height; <i>max crown width</i> limits the crown diameter (m).<br><br>"
            "<b>Outputs</b> in the output folder: <tt>tree_tops.gpkg</tt>, <tt>crowns.tif</tt> (tree ID per cell), "
            "<tt>chm.tif</tt>, <tt>chm_filled.tif</tt> (with pit filling) and <tt>&lt;input&gt;_segmented.laz</tt> "
            "with the attribute <tt>treeID</tt> (0 = no tree). Existing files with these names are replaced.<br><br>"
            "<b>Threads</b>: one file is processed with several threads; several files are processed in parallel, "
            "one file per thread (memory use grows with the number of threads).<br><br>"
            "The processing cannot be canceled once lasR is running."
        )

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterMultipleLayers(
            self.INPUT_FILES, tr("Input LAS/LAZ files"), SOURCE_FILE, optional=True))
        self.addParameter(QgsProcessingParameterFile(
            self.INPUT_FOLDER, tr("Input folder with LAS/LAZ files"), behavior=FILE_FOLDER, optional=True))
        self.addParameter(QgsProcessingParameterBoolean(
            self.CLASSIFY_GROUND, tr("Classify ground with CSF"), defaultValue=True))
        self.addParameter(number_parameter(
            self.CHM_RESOLUTION, tr("CHM resolution (m)"), NUMBER_DOUBLE, defaultValue=0.5, minValue=0.05))
        self.addParameter(QgsProcessingParameterBoolean(
            self.PIT_FILL, tr("Pit fill the CHM"), defaultValue=True))
        self.addParameter(number_parameter(
            self.WINDOW_SIZE, tr("Tree tops: window size (m)"), NUMBER_DOUBLE, defaultValue=5.0, minValue=0.1))
        self.addParameter(number_parameter(
            self.MIN_HEIGHT, tr("Tree tops: minimum height (m)"), NUMBER_DOUBLE, defaultValue=2.0, minValue=0.0))
        self.addParameter(number_parameter(
            self.TH_TREE, tr("Region growing: th_tree (m)"), NUMBER_DOUBLE, defaultValue=2.0, minValue=0.0))
        self.addParameter(number_parameter(
            self.TH_SEED, tr("Region growing: th_seed"), NUMBER_DOUBLE, defaultValue=0.45, minValue=0.0, maxValue=1.0))
        self.addParameter(number_parameter(
            self.TH_CR, tr("Region growing: th_cr"), NUMBER_DOUBLE, defaultValue=0.55, minValue=0.0, maxValue=1.0))
        self.addParameter(number_parameter(
            self.MAX_CROWN_WIDTH, tr("Region growing: max crown width (m)"), NUMBER_DOUBLE,
            defaultValue=20.0, minValue=0.1))
        self.addParameter(QgsProcessingParameterBoolean(
            self.WRITE_POINT_CLOUD, tr("Write segmented point cloud (LAZ with treeID)"), defaultValue=True))
        cpus = os.cpu_count() or 1
        self.addParameter(number_parameter(
            self.THREADS, tr("Number of threads"), NUMBER_INTEGER,
            defaultValue=max(1, cpus // 2), minValue=1, maxValue=cpus))
        self.addParameter(QgsProcessingParameterFolderDestination(
            self.OUTPUT_FOLDER, tr("Output folder")))

        self.addOutput(QgsProcessingOutputVectorLayer(self.TREE_TOPS, tr("Tree tops")))
        self.addOutput(QgsProcessingOutputRasterLayer(self.CROWNS, tr("Crowns")))
        self.addOutput(QgsProcessingOutputRasterLayer(self.CHM, tr("Canopy height model")))
        self.addOutput(QgsProcessingOutputMultipleLayers(self.SEGMENTED_POINT_CLOUDS, tr("Segmented point clouds")))

    def _inputs(self, parameters, context):
        files = self.parameterAsFileList(parameters, self.INPUT_FILES, context)
        folder = self.parameterAsFile(parameters, self.INPUT_FOLDER, context)
        return collect_input_files(files, folder or None)

    def checkParameterValues(self, parameters, context):
        ok, message = super().checkParameterValues(parameters, context)
        if not ok:
            return ok, message
        folder = self.parameterAsFile(parameters, self.INPUT_FOLDER, context)
        if folder and not os.path.isdir(folder):
            return False, tr("Input folder does not exist: {}").format(folder)
        files = self._inputs(parameters, context)
        if not files:
            return False, tr("Select LAS/LAZ files or a folder containing LAS/LAZ files.")
        missing = [f for f in files if not os.path.isfile(f)]
        if missing:
            return False, tr("Input file not found: {}").format(missing[0])
        return True, ""

    def processAlgorithm(self, parameters, context, feedback):
        try:
            pylasr = pylasr_installer.load_pylasr()
        except pylasr_installer.PylasrInstallError as e:
            raise QgsProcessingException(str(e))
        if pylasr is None:
            raise QgsProcessingException(tr(
                "pylasr (lasR) is not installed. Install it with Plugins > ALS Trees Segmentation > "
                "Install / update pylasr, then run the algorithm again."))

        files = self._inputs(parameters, context)
        out_dir = self.parameterAsString(parameters, self.OUTPUT_FOLDER, context)
        params = SegmentationParameters(
            classify_ground=self.parameterAsBoolean(parameters, self.CLASSIFY_GROUND, context),
            chm_resolution=self.parameterAsDouble(parameters, self.CHM_RESOLUTION, context),
            pit_fill=self.parameterAsBoolean(parameters, self.PIT_FILL, context),
            window_size=self.parameterAsDouble(parameters, self.WINDOW_SIZE, context),
            min_height=self.parameterAsDouble(parameters, self.MIN_HEIGHT, context),
            th_tree=self.parameterAsDouble(parameters, self.TH_TREE, context),
            th_seed=self.parameterAsDouble(parameters, self.TH_SEED, context),
            th_cr=self.parameterAsDouble(parameters, self.TH_CR, context),
            max_crown_width=self.parameterAsDouble(parameters, self.MAX_CROWN_WIDTH, context),
            write_point_cloud=self.parameterAsBoolean(parameters, self.WRITE_POINT_CLOUD, context),
            threads=self.parameterAsInt(parameters, self.THREADS, context),
        )

        feedback.pushInfo(tr("lasR {} (pylasr {})").format(pylasr.__version__.split("+")[0], pylasr.__version__))
        feedback.pushInfo(tr("{} input file(s), output folder {}").format(len(files), out_dir))
        for f in files:
            feedback.pushDebugInfo(f)

        try:
            outputs = run_segmentation(pylasr, files, out_dir, params,
                                       progress=feedback.setProgress, log=feedback.pushDebugInfo)
        except Exception as e:
            raise QgsProcessingException(tr("Tree segmentation failed: {}").format(e))

        layers = [
            (outputs.tree_tops, self.TREE_TOPS, tr("Tree tops")),
            (outputs.crowns, self.CROWNS, tr("Crowns")),
            (outputs.chm_filled or outputs.chm, self.CHM, tr("Canopy height model")),
        ]
        for path, output_name, layer_name in layers:
            if os.path.exists(path):
                context.addLayerToLoadOnCompletion(
                    path, QgsProcessingContext.LayerDetails(layer_name, context.project(), output_name))
        if os.path.exists(outputs.crowns):
            # Processing applies post-processors after this algorithm instance may be gone
            _POST_PROCESSORS[outputs.crowns] = CrownsStyler()
            context.layerToLoadOnCompletionDetails(outputs.crowns).setPostProcessor(_POST_PROCESSORS[outputs.crowns])

        feedback.pushInfo(tr("Tree tops: {}").format(outputs.tree_tops))
        feedback.pushInfo(tr("Crowns: {}").format(outputs.crowns))
        for p in outputs.point_clouds:
            feedback.pushInfo(tr("Segmented point cloud: {}").format(p))

        return {
            self.OUTPUT_FOLDER: out_dir,
            self.TREE_TOPS: outputs.tree_tops,
            self.CROWNS: outputs.crowns,
            self.CHM: outputs.chm_filled or outputs.chm,
            self.SEGMENTED_POINT_CLOUDS: outputs.point_clouds,
        }
