import os

from qgis.core import (
    Qgis,
    QgsFillSymbol,
    QgsMarkerSymbol,
    QgsPointCloudLayer,
    QgsProcessingAlgorithm,
    QgsProcessingContext,
    QgsProcessingException,
    QgsProcessingLayerPostProcessorInterface,
    QgsProcessingOutputMultipleLayers,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterDefinition,
    QgsProcessingParameterFile,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterNumber,
)
from qgis.PyQt.QtCore import QCoreApplication
from qgis.PyQt.QtGui import QIcon

from . import pylasr_installer
from .segmentation import SegmentationParameters, collect_input_files, duplicate_stems, run_segmentation

# Enum names moved to Qgis.* in QGIS 3.36; keep older versions working
try:
    NUMBER_DOUBLE = Qgis.ProcessingNumberParameterType.Double
    NUMBER_INTEGER = Qgis.ProcessingNumberParameterType.Integer
    FILE_FOLDER = Qgis.ProcessingFileParameterBehavior.Folder
    FLAG_ADVANCED = Qgis.ProcessingParameterFlag.Advanced
except AttributeError:
    NUMBER_DOUBLE = QgsProcessingParameterNumber.Double
    NUMBER_INTEGER = QgsProcessingParameterNumber.Integer
    FILE_FOLDER = QgsProcessingParameterFile.Folder
    FLAG_ADVANCED = QgsProcessingParameterDefinition.FlagAdvanced


def tr(text):
    return QCoreApplication.translate("AlsTreeSegmentation", text)


# Post-processors by output path; must outlive the algorithm instance
_POST_PROCESSORS = {}


class SymbolStyler(QgsProcessingLayerPostProcessorInterface):
    def __init__(self, symbol_factory):
        super().__init__()
        self.symbol_factory = symbol_factory

    def postProcessLayer(self, layer, context, feedback):
        if layer.isValid() and hasattr(layer, "renderer") and hasattr(layer.renderer(), "setSymbol"):
            layer.renderer().setSymbol(self.symbol_factory())
            layer.triggerRepaint()


def crown_symbol():
    return QgsFillSymbol.createSimple(
        {"color": "46,125,50,40", "outline_color": "27,94,32,255", "outline_width": "0.4"})


def top_symbol():
    return QgsMarkerSymbol.createSimple(
        {"name": "circle", "color": "229,57,53,255", "outline_color": "255,255,255,255", "size": "1.8"})


def point_cloud_crs(path):
    """CRS from the file header (invalid CRS if unknown); no index or statistics are built."""
    options = QgsPointCloudLayer.LayerOptions()
    options.skipIndexGeneration = True
    options.skipStatisticsCalculation = True
    provider = "copc" if path.lower().endswith(".copc.laz") else "pdal"
    layer = QgsPointCloudLayer(path, os.path.basename(path), provider, options)
    if not layer.isValid():
        return None
    return layer.crs()


def files_without_projected_crs(files):
    """(file name, reason) for every file whose CRS is missing or not projected."""
    problems = []
    for path in files:
        crs = point_cloud_crs(path)
        name = os.path.basename(path)
        if crs is None:
            problems.append((name, tr("file could not be read")))
        elif not crs.isValid():
            problems.append((name, tr("no coordinate reference system")))
        elif crs.isGeographic():
            problems.append((name, tr("geographic CRS {}").format(crs.authid() or crs.description())))
    return problems


def number_parameter(name, description, number_type, decimals=2, advanced=False, **kwargs):
    parameter = QgsProcessingParameterNumber(name, description, number_type, **kwargs)
    if number_type == NUMBER_DOUBLE:
        parameter.setMetadata({"widget_wrapper": {"decimals": decimals}})
    if advanced:
        parameter.setFlags(parameter.flags() | FLAG_ADVANCED)
    return parameter


class TreeSegmentationAlgorithm(QgsProcessingAlgorithm):
    INPUT_FOLDER = "INPUT_FOLDER"
    REMOVE_NOISE = "REMOVE_NOISE"
    NOISE_VOXEL_SIZE = "NOISE_VOXEL_SIZE"
    NOISE_MIN_POINTS = "NOISE_MIN_POINTS"
    CLASSIFY_GROUND = "CLASSIFY_GROUND"
    GROUND_DECIMATION = "GROUND_DECIMATION"
    DTM_RESOLUTION = "DTM_RESOLUTION"
    CHM_RESOLUTION = "CHM_RESOLUTION"
    PIT_FILL = "PIT_FILL"
    SMOOTH = "SMOOTH"
    WINDOW_SIZE = "WINDOW_SIZE"
    MIN_HEIGHT = "MIN_HEIGHT"
    TH_TREE = "TH_TREE"
    TH_SEED = "TH_SEED"
    TH_CR = "TH_CR"
    MAX_CROWN_WIDTH = "MAX_CROWN_WIDTH"
    THREADS = "THREADS"
    CHUNK = "CHUNK"
    OUTPUT_FOLDER = "OUTPUT_FOLDER"
    KEEP_CHM = "KEEP_CHM"
    KEEP_DTM = "KEEP_DTM"
    KEEP_ECHM = "KEEP_ECHM"
    KEEP_NORMALIZED = "KEEP_NORMALIZED"
    INTERMEDIATE_FOLDER = "INTERMEDIATE_FOLDER"

    TREE_TOPS = "TREE_TOPS"
    CROWNS = "CROWNS"
    CHM = "CHM"
    DTM = "DTM"
    ECHM = "ECHM"
    NORMALIZED = "NORMALIZED"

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
            "Segments individual trees in airborne laser scanning point clouds with lasR.<br><br>"
            "<b>Input requirements</b>"
            "<ul>"
            "<li>A folder with one or more <tt>.las</tt>, <tt>.laz</tt> or <tt>.copc.laz</tt> files (not "
            "recursive). All files are processed as one data set: adjacent tiles with the same CRS.</li>"
            "<li>Each file must have a <b>projected coordinate reference system</b> (units in meters). Files "
            "without CRS or with a geographic CRS (e.g. EPSG:4326) are rejected: assign a projected CRS first.</li>"
            "<li>Without CSF ground classification, the files must contain ground points (class 2).</li>"
            "<li>Two files must not differ only in the extension (e.g. <tt>tile.las</tt> and <tt>tile.laz</tt>), "
            "because their outputs would get the same names.</li>"
            "</ul>"
            "<b>Processing steps</b>"
            "<ul>"
            "<li>Classify and remove noise (isolated voxel filter; optional)</li>"
            "<li>Classify ground (cloth simulation filtering, CSF; optional)</li>"
            "<li>Decimate the ground points (one point per cell; optional)</li>"
            "<li>Triangulate the ground points (TIN) &rarr; DTM</li>"
            "<li>Normalize the point cloud (Z = height above ground)</li>"
            "<li>CHM: highest point per cell</li>"
            "<li>CHM enhancement: pit filling (St-Onge 2008; optional) and smoothing (mean filter; optional)</li>"
            "<li>Tree tops: local maxima of the enhanced CHM. <i>Window size</i> = diameter of the moving "
            "window (m); a tree top is the highest cell in the window and at least <i>minimum height</i> high.</li>"
            "<li>Crowns: region growing (Dalponte &amp; Coomes 2016). A cell joins a crown if it is higher than "
            "<i>th_tree</i> (m), than <i>th_seed</i> &times; tree top height and than <i>th_cr</i> &times; mean "
            "crown height; <i>max crown width</i> limits the crown diameter (m).</li>"
            "<li>Vectorize tree tops and crowns, write all outputs per input file</li>"
            "</ul>"
            "<b>Outputs</b>: every output is named after its input file (file name without <tt>.las</tt> / "
            "<tt>.laz</tt>, e.g. <tt>tile.copc.laz</tt> &rarr; <tt>tile.copc</tt>), so several input files do not "
            "overwrite each other."
            "<ul>"
            "<li>Output folder: <tt>&lt;name&gt;_tree_tops.gpkg</tt> (points; <tt>treeID</tt>, <tt>height</tt> = "
            "tree height in m) and <tt>&lt;name&gt;_crowns.gpkg</tt> (polygons; <tt>treeID</tt>, <tt>height</tt>, "
            "<tt>area_m2</tt>). A tree and its whole crown belong to the file containing the tree top.</li>"
            "<li>Optional intermediate products (otherwise deleted): <tt>&lt;name&gt;_chm.tif</tt>, "
            "<tt>&lt;name&gt;_dtm.tif</tt>, <tt>&lt;name&gt;_echm.tif</tt> (enhanced CHM used for the detection; "
            "rasters clipped to the extent of the input file) and <tt>&lt;name&gt;_normalized.laz</tt> "
            "(Z = height above ground, attribute <tt>treeID</tt>). Written to the folder for intermediate "
            "products, or to the output folder if none is set.</li>"
            "<li>Existing files with these names are replaced.</li>"
            "</ul>"
            "<b>Threads / chunks</b>: without chunks, one file is processed with all threads and several files "
            "in parallel (one file per thread). With a <i>chunk size</i> &gt; 0 the data are cut into square "
            "chunks of that size, processed in parallel; this lowers the memory needed for large files.<br><br>"
            "The processing cannot be canceled once lasR is running."
        )

    def initAlgorithm(self, config=None):
        # Defaults come from SegmentationParameters, the single source for the GUI and scripts
        default = SegmentationParameters()
        self.addParameter(QgsProcessingParameterFile(
            self.INPUT_FOLDER, tr("Input folder with LAS / LAZ / COPC files"), behavior=FILE_FOLDER))
        self.addParameter(QgsProcessingParameterBoolean(
            self.REMOVE_NOISE, tr("Classify and remove noise"), defaultValue=default.remove_noise))
        self.addParameter(number_parameter(
            self.NOISE_VOXEL_SIZE, tr("Noise: voxel size (m)"), NUMBER_DOUBLE, advanced=True,
            defaultValue=default.noise_voxel_size, minValue=0.1))
        self.addParameter(number_parameter(
            self.NOISE_MIN_POINTS, tr("Noise: minimum number of points in the neighbourhood"), NUMBER_INTEGER,
            advanced=True, defaultValue=default.noise_min_points, minValue=1))
        self.addParameter(QgsProcessingParameterBoolean(
            self.CLASSIFY_GROUND, tr("Classify ground with CSF (cloth simulation filtering)"),
            defaultValue=default.classify_ground))
        self.addParameter(number_parameter(
            self.GROUND_DECIMATION, tr("Ground decimation: one point per cell of [meters], 0 = off"), NUMBER_DOUBLE,
            defaultValue=default.ground_decimation, minValue=0.0))
        self.addParameter(number_parameter(
            self.DTM_RESOLUTION, tr("DTM resolution [meters]"), NUMBER_DOUBLE,
            defaultValue=default.dtm_resolution, minValue=0.05))
        self.addParameter(number_parameter(
            self.CHM_RESOLUTION, tr("CHM resolution [meters])"), NUMBER_DOUBLE,
            defaultValue=default.chm_resolution, minValue=0.05))
        self.addParameter(QgsProcessingParameterBoolean(
            self.PIT_FILL, tr("CHM enhancement: pit filling (St-Onge 2008)"), defaultValue=default.pit_fill))
        self.addParameter(number_parameter(
            self.SMOOTH, tr("CHM smoothing window [meters], 0 = off"), NUMBER_DOUBLE,
            defaultValue=default.smooth, minValue=0.0))
        self.addParameter(number_parameter(
            self.WINDOW_SIZE, tr("Tree tops: window size [meters]"), NUMBER_DOUBLE,
            defaultValue=default.window_size, minValue=0.1))
        self.addParameter(number_parameter(
            self.MIN_HEIGHT, tr("Tree tops: minimum height [meters]"), NUMBER_DOUBLE,
            defaultValue=default.min_height, minValue=0.0))
        self.addParameter(number_parameter(
            self.TH_TREE, tr("Region growing: th_tree [meters]"), NUMBER_DOUBLE,
            defaultValue=default.th_tree, minValue=0.0))
        self.addParameter(number_parameter(
            self.TH_SEED, tr("Region growing: th_seed"), NUMBER_DOUBLE,
            defaultValue=default.th_seed, minValue=0.0, maxValue=1.0))
        self.addParameter(number_parameter(
            self.TH_CR, tr("Region growing: th_cr"), NUMBER_DOUBLE,
            defaultValue=default.th_cr, minValue=0.0, maxValue=1.0))
        self.addParameter(number_parameter(
            self.MAX_CROWN_WIDTH, tr("Region growing: max crown width [meters]"), NUMBER_DOUBLE,
            defaultValue=default.max_crown_width, minValue=0.1))
        cpus = os.cpu_count() or 1
        self.addParameter(number_parameter(
            self.THREADS, tr("Number of threads"), NUMBER_INTEGER,
            defaultValue=min(default.threads, cpus), minValue=1, maxValue=cpus))
        self.addParameter(number_parameter(
            self.CHUNK, tr("Chunk size [meters], 0 = whole files"), NUMBER_DOUBLE,
            defaultValue=default.chunk, minValue=0.0))

        self.addParameter(QgsProcessingParameterFolderDestination(
            self.OUTPUT_FOLDER, tr("Output folder (tree tops, crowns)")))
        self.addParameter(QgsProcessingParameterBoolean(
            self.KEEP_CHM, tr("Keep CHM (<name>_chm.tif)"), defaultValue=default.keep_chm))
        self.addParameter(QgsProcessingParameterBoolean(
            self.KEEP_DTM, tr("Keep DTM (<name>_dtm.tif)"), defaultValue=default.keep_dtm))
        self.addParameter(QgsProcessingParameterBoolean(
            self.KEEP_ECHM, tr("Keep enhanced CHM (<name>_echm.tif)"), defaultValue=default.keep_echm))
        self.addParameter(QgsProcessingParameterBoolean(
            self.KEEP_NORMALIZED, tr("Keep normalized point cloud (<name>_normalized.laz)"),
            defaultValue=default.keep_normalized))
        self.addParameter(QgsProcessingParameterFolderDestination(
            self.INTERMEDIATE_FOLDER, tr("Folder for intermediate products (default: output folder)"),
            optional=True, createByDefault=False))

        self.addOutput(QgsProcessingOutputMultipleLayers(self.TREE_TOPS, tr("Tree tops")))
        self.addOutput(QgsProcessingOutputMultipleLayers(self.CROWNS, tr("Crowns")))
        self.addOutput(QgsProcessingOutputMultipleLayers(self.CHM, tr("CHM")))
        self.addOutput(QgsProcessingOutputMultipleLayers(self.DTM, tr("DTM")))
        self.addOutput(QgsProcessingOutputMultipleLayers(self.ECHM, tr("Enhanced CHM")))
        self.addOutput(QgsProcessingOutputMultipleLayers(self.NORMALIZED, tr("Normalized point clouds")))

    def checkParameterValues(self, parameters, context):
        ok, message = super().checkParameterValues(parameters, context)
        if not ok:
            return ok, message
        folder = self.parameterAsFile(parameters, self.INPUT_FOLDER, context)
        if not folder or not os.path.isdir(folder):
            return False, tr("Input folder does not exist: {}").format(folder)
        files = collect_input_files(folder)
        if not files:
            return False, tr("The input folder contains no .las, .laz or .copc.laz files: {}").format(folder)
        duplicates = duplicate_stems(files)
        if duplicates:
            return False, tr(
                "Several input files would get the same output file names (e.g. tile.las and tile.laz): {}. "
                "Rename or remove one of them.").format(", ".join(duplicates))
        problems = files_without_projected_crs(files)
        if problems:
            return False, tr(
                "The input point clouds must have a projected coordinate reference system (units in meters). "
                "Please assign a projected coordinate reference system to these files and run the algorithm "
                "again:\n{}").format("\n".join("{}: {}".format(name, reason) for name, reason in problems))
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

        b = lambda name: self.parameterAsBoolean(parameters, name, context)  # noqa: E731
        d = lambda name: self.parameterAsDouble(parameters, name, context)  # noqa: E731
        i = lambda name: self.parameterAsInt(parameters, name, context)  # noqa: E731
        files = collect_input_files(self.parameterAsFile(parameters, self.INPUT_FOLDER, context))
        out_dir = self.parameterAsString(parameters, self.OUTPUT_FOLDER, context)
        intermediate_dir = self.parameterAsString(parameters, self.INTERMEDIATE_FOLDER, context) or out_dir
        params = SegmentationParameters(
            remove_noise=b(self.REMOVE_NOISE),
            noise_voxel_size=d(self.NOISE_VOXEL_SIZE),
            noise_min_points=i(self.NOISE_MIN_POINTS),
            classify_ground=b(self.CLASSIFY_GROUND),
            ground_decimation=d(self.GROUND_DECIMATION),
            dtm_resolution=d(self.DTM_RESOLUTION),
            chm_resolution=d(self.CHM_RESOLUTION),
            pit_fill=b(self.PIT_FILL),
            smooth=d(self.SMOOTH),
            window_size=d(self.WINDOW_SIZE),
            min_height=d(self.MIN_HEIGHT),
            th_tree=d(self.TH_TREE),
            th_seed=d(self.TH_SEED),
            th_cr=d(self.TH_CR),
            max_crown_width=d(self.MAX_CROWN_WIDTH),
            threads=i(self.THREADS),
            chunk=d(self.CHUNK),
            keep_chm=b(self.KEEP_CHM),
            keep_dtm=b(self.KEEP_DTM),
            keep_echm=b(self.KEEP_ECHM),
            keep_normalized=b(self.KEEP_NORMALIZED),
        )

        feedback.pushInfo(tr("pylasr {}").format(pylasr.__version__))
        feedback.pushInfo(tr("{} input file(s)").format(len(files)))
        for f in files:
            feedback.pushDebugInfo(f)

        try:
            outputs = run_segmentation(pylasr, files, out_dir, params, intermediate_dir,
                                       progress=feedback.setProgress, log=feedback.pushDebugInfo)
        except Exception as e:
            raise QgsProcessingException(tr("Tree segmentation failed: {}").format(e))

        feedback.pushInfo(tr("{} tree tops, {} crowns").format(outputs.n_trees, outputs.n_crowns))
        layers = [
            (outputs.dtm, self.DTM, tr("DTM"), "_dtm.tif", None),
            (outputs.chm, self.CHM, tr("CHM"), "_chm.tif", None),
            (outputs.echm, self.ECHM, tr("Enhanced CHM"), "_echm.tif", None),
            (outputs.crowns, self.CROWNS, tr("Crowns"), "_crowns.gpkg", crown_symbol),
            (outputs.tree_tops, self.TREE_TOPS, tr("Tree tops"), "_tree_tops.gpkg", top_symbol),
        ]
        for order, (paths, output_name, layer_name, suffix, symbol) in enumerate(layers):
            for path in paths:
                if not os.path.exists(path):
                    continue
                stem = os.path.basename(path)[:-len(suffix)]
                details = QgsProcessingContext.LayerDetails(
                    "{} {}".format(layer_name, stem), context.project(), output_name)
                details.layerSortKey = order
                context.addLayerToLoadOnCompletion(path, details)
                if symbol is not None:
                    # Processing applies post-processors after this algorithm instance may be gone
                    _POST_PROCESSORS[path] = SymbolStyler(symbol)
                    context.layerToLoadOnCompletionDetails(path).setPostProcessor(_POST_PROCESSORS[path])
        for path in outputs.normalized:
            feedback.pushInfo(tr("Normalized point cloud: {}").format(path))

        return {
            self.OUTPUT_FOLDER: out_dir,
            self.TREE_TOPS: outputs.tree_tops,
            self.CROWNS: outputs.crowns,
            self.CHM: outputs.chm,
            self.DTM: outputs.dtm,
            self.ECHM: outputs.echm,
            self.NORMALIZED: outputs.normalized,
        }
