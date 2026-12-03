"""Tests the plugin headless in the QGIS Python environment (Windows).

  python-qgis-ltr.bat tests\\test_algorithm.py <folder with lasR example data>

The example data are lasR's inst/extdata files (e.g. pylasr-windows-wheels\\lasR\\inst\\extdata).
pylasr is installed from the pinned release into a temporary folder, not into the QGIS profile.
"""

import os
import shutil
import sys
import tempfile
import traceback

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from qgis.core import QgsApplication, QgsProcessingContext, QgsProcessingFeedback, QgsRasterLayer, QgsVectorLayer  # noqa: E402

app = QgsApplication([], False)
app.initQgis()
# The Processing framework is a core plugin
sys.path.append(os.path.join(QgsApplication.pkgDataPath(), "python", "plugins"))

import processing  # noqa: E402
from processing.core.Processing import Processing  # noqa: E402

Processing.initialize()

from als_trees_segmentation import pylasr_installer  # noqa: E402
from als_trees_segmentation.provider import AlsTreesSegmentationProvider  # noqa: E402

ALG = "alstreessegmentation:treesegmentation"
TMP = tempfile.mkdtemp(prefix="als_trees_test_")
pylasr_installer.dependencies_dir = lambda: os.path.join(TMP, "dependencies")
failures = []


def check(name, condition, detail=""):
    print(f"[{'PASS' if condition else 'FAIL'}] {name}{': ' + str(detail) if detail != '' else ''}", flush=True)
    if not condition:
        failures.append(name)


def unique_ids(raster_path):
    from osgeo import gdal
    import numpy as np
    ds = gdal.Open(raster_path)
    band = ds.GetRasterBand(1)
    data = band.ReadAsArray()
    nodata = band.GetNoDataValue()
    mask = np.isfinite(data) & (data > 0)
    if nodata is not None:
        mask &= data != nodata
    return set(np.unique(data[mask]).astype(int).tolist())


def point_tree_ids(pylasr, laz, tmp):
    """treeIDs stored in a segmented LAZ (max per 1 m cell)."""
    out = os.path.join(tmp, "treeid_check.tif")
    p = pylasr.rasterize(1.0, 1.0, ["treeID_max"], ofile=out)
    p.set_verbose(False)
    p.execute([laz])
    return unique_ids(out)


def run(params):
    feedback = QgsProcessingFeedback()
    context = QgsProcessingContext()
    return processing.run(ALG, params, context=context, feedback=feedback)


def main(extdata):
    provider = AlsTreesSegmentationProvider()  # must stay referenced, like in the plugin
    QgsApplication.processingRegistry().addProvider(provider)
    main.provider = provider
    single = os.path.join(extdata, "MixedConifer.las")

    # --- install pylasr like the plugin does
    check("pylasr not installed yet", pylasr_installer.load_pylasr() is None or "pylasr" in sys.modules)
    wheel = pylasr_installer.select_wheel(pylasr_installer.fetch_manifest())
    folder = pylasr_installer.install(wheel)
    pylasr, restart = pylasr_installer.activate(folder)
    check("pylasr installed from release", not restart and pylasr.__version__ == wheel["pylasr_version"],
          pylasr.__version__)

    # --- parameter validation
    alg = QgsApplication.processingRegistry().algorithmById(ALG)
    ok, msg = alg.checkParameterValues({"OUTPUT_FOLDER": TMP}, QgsProcessingContext())
    check("rejects missing input", not ok, msg)

    # --- 1: single file, defaults
    out1 = os.path.join(TMP, "single")
    res = run({"INPUT_FILES": [single], "OUTPUT_FOLDER": out1})
    tops = QgsVectorLayer(res["TREE_TOPS"], "tops", "ogr")
    crowns = QgsRasterLayer(res["CROWNS"], "crowns")
    crown_ids = unique_ids(res["CROWNS"])
    check("tree tops layer", tops.isValid() and tops.featureCount() > 100, tops.featureCount())
    check("crowns raster", crowns.isValid() and len(crown_ids) > 100, len(crown_ids))
    check("CHM is pit filled", res["CHM"].endswith("chm_filled.tif") and os.path.exists(res["CHM"]))
    check("CRS kept", crowns.crs().authid() == "EPSG:26912", crowns.crs().authid())
    check("band names", crowns.bandName(1).endswith("treeID") and
          QgsRasterLayer(res["CHM"], "chm").bandName(1).endswith("CHM"), crowns.bandName(1))
    check("one segmented LAZ", [os.path.basename(p) for p in res["SEGMENTED_POINT_CLOUDS"]] ==
          ["MixedConifer_segmented.laz"], res["SEGMENTED_POINT_CLOUDS"])
    laz_ids = point_tree_ids(pylasr, res["SEGMENTED_POINT_CLOUDS"][0], TMP)
    check("points carry crown treeIDs", len(laz_ids) > 100 and laz_ids <= crown_ids,
          f"{len(laz_ids)} IDs in LAZ, {len(laz_ids - crown_ids)} not in crowns")

    # --- 2: rerun into the same folder: blocked while a result is open, then replaced
    try:
        run({"INPUT_FILES": [single], "OUTPUT_FOLDER": out1})
        check("open output reported", False, "no error")
    except Exception as e:
        check("open output reported", "is in use" in str(e), str(e)[-90:])
    tops_count = tops.featureCount()
    del tops, crowns  # release the files

    # no CSF, no pit fill, no LAZ
    classified = res["SEGMENTED_POINT_CLOUDS"][0]
    res2 = run({"INPUT_FILES": [classified], "OUTPUT_FOLDER": out1, "CLASSIFY_GROUND": False,
                "PIT_FILL": False, "WRITE_POINT_CLOUD": False, "WINDOW_SIZE": 3, "THREADS": 1})
    check("without CSF/pit fill", os.path.basename(res2["CHM"]) == "chm.tif"
          and not os.path.exists(os.path.join(out1, "chm_filled.tif")) and not res2["SEGMENTED_POINT_CLOUDS"])
    tops2 = QgsVectorLayer(res2["TREE_TOPS"], "tops", "ogr").featureCount()
    check("smaller window finds more tree tops", tops2 > tops_count, f"{tops2} vs {tops_count}")

    # --- 3: folder with 4 tiles
    tiles = os.path.join(TMP, "tiles")
    os.makedirs(tiles)
    t = pylasr.write_las(os.path.join(tiles, "*.las"))
    t.set_chunk(50)
    t.set_verbose(False)
    t.execute([single])
    tile_files = sorted(os.listdir(tiles))
    check("tiles created", len(tile_files) > 1, tile_files)
    out3 = os.path.join(TMP, "tiled")
    res3 = run({"INPUT_FOLDER": tiles, "OUTPUT_FOLDER": out3, "THREADS": 2})
    tile_ids = unique_ids(res3["CROWNS"])
    check("tiles: one crowns raster over all tiles", abs(len(tile_ids) - len(crown_ids)) <= 0.1 * len(crown_ids),
          f"{len(tile_ids)} crowns (single file: {len(crown_ids)})")
    check("tiles: one segmented LAZ per tile", len(res3["SEGMENTED_POINT_CLOUDS"]) == len(tile_files),
          [os.path.basename(p) for p in res3["SEGMENTED_POINT_CLOUDS"]])
    ids_per_tile = [point_tree_ids(pylasr, p, TMP) for p in res3["SEGMENTED_POINT_CLOUDS"]]
    check("tiles: treeIDs match the merged crowns raster", set().union(*ids_per_tile) <= tile_ids)


if __name__ == "__main__":
    extdata = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(REPO), "pylasr-windows-wheels", "lasR", "inst", "extdata")
    try:
        main(extdata)
    except Exception:
        traceback.print_exc()
        failures.append("exception")
    print("ALL TESTS PASSED" if not failures else f"FAILED: {failures}")
    app.exitQgis()
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1 if failures else 0)
