"""Tests the plugin headless in the QGIS Python environment (Windows).

  python-qgis-ltr.bat tests\\test_algorithm.py [folder with lasR example data]

The example data are lasR's inst/extdata files (default: ..\\pylasr-windows-wheels\\lasR\\inst\\extdata).
pylasr is installed from the pinned release into a temporary folder, not into the QGIS profile.
"""

import os
import shutil
import sys
import tempfile
import traceback

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from qgis.core import QgsApplication, QgsProcessingContext, QgsProcessingFeedback, QgsVectorLayer, QgsWkbTypes  # noqa: E402

app = QgsApplication([], False)
app.initQgis()
# The Processing framework is a core plugin
sys.path.append(os.path.join(QgsApplication.pkgDataPath(), "python", "plugins"))

import processing  # noqa: E402
from processing.core.Processing import Processing  # noqa: E402

Processing.initialize()

from als_trees_segmentation import pylasr_installer  # noqa: E402
from als_trees_segmentation.provider import AlsTreesSegmentationProvider  # noqa: E402
from als_trees_segmentation.segmentation import SegmentationParameters, extent_filters, read_las_header  # noqa: E402

ALG = "alstreessegmentation:treesegmentation"
TMP = tempfile.mkdtemp(prefix="als_trees_test_")
pylasr_installer.dependencies_dir = lambda: os.path.join(TMP, "dependencies")
failures = []


def check(name, condition, detail=""):
    print(f"[{'PASS' if condition else 'FAIL'}] {name}{': ' + str(detail) if detail != '' else ''}", flush=True)
    if not condition:
        failures.append(name)


def run(params):
    return processing.run(ALG, params, context=QgsProcessingContext(), feedback=QgsProcessingFeedback())


def features(path):
    layer = QgsVectorLayer(path, "l", "ogr")
    rows = [(f.geometry(), {n: f[n] for n in layer.fields().names()}) for f in layer.getFeatures()]
    return layer.wkbType(), layer.fields().names(), rows


def count_points(pylasr, files, *filters):
    """Number of points matching all filters."""
    p = pylasr.summarise(filter=list(filters)) if filters else pylasr.summarise()
    p.set_verbose(False)
    return p.execute(files)["data"][0]["summary"]["npoints"]


def raster_ids(pylasr, laz, tmp):
    """treeIDs stored in a LAZ (max per 1 m cell)."""
    import numpy as np
    from osgeo import gdal
    out = os.path.join(tmp, "treeid_check.tif")
    p = pylasr.rasterize(1.0, 1.0, ["treeID_max"], ofile=out)
    p.set_verbose(False)
    p.execute([laz])
    ds = gdal.Open(out)
    data = ds.GetRasterBand(1).ReadAsArray()
    ids = set(np.unique(data[np.isfinite(data) & (data > 0)]).astype(int).tolist())
    ds = None
    os.remove(out)
    return ids


def files_in(folder):
    return sorted(os.listdir(folder))


def main(extdata):
    provider = AlsTreesSegmentationProvider()  # must stay referenced, like in the plugin
    QgsApplication.processingRegistry().addProvider(provider)

    wheel_file = os.environ.get("ALS_TEST_WHEEL")
    if wheel_file:  # unreleased build: same install path, file:// URL
        import json
        from pathlib import Path
        with open(wheel_file + ".json", encoding="utf-8") as f:
            wheel = json.load(f)
        wheel["url"] = Path(wheel_file).resolve().as_uri()
    else:
        wheel = pylasr_installer.select_wheel(pylasr_installer.fetch_manifest())
    pylasr, restart = pylasr_installer.activate(pylasr_installer.install(wheel))
    check("pylasr installed", not restart and pylasr.__version__ == wheel["pylasr_version"]
          and pylasr_installer.is_supported(pylasr.__version__), pylasr.__version__)

    # Inputs: one LAZ file, and the same data as LAZ tiles
    single = os.path.join(TMP, "single")
    tiles = os.path.join(TMP, "tiles")
    for folder, chunk in ((single, 0), (tiles, 50)):
        os.makedirs(folder)
        p = pylasr.write_las(os.path.join(folder, "*.laz"))
        p.set_verbose(False)
        if chunk:
            p.set_chunk(chunk)
        p.execute([os.path.join(extdata, "MixedConifer.las")])

    # --- parameter validation
    alg = QgsApplication.processingRegistry().algorithmById(ALG)
    empty = os.path.join(TMP, "empty")
    os.makedirs(empty)
    shutil.copy(os.path.join(extdata, "Example.pcd"), empty)
    ok, msg = alg.checkParameterValues({"INPUT_FOLDER": empty, "OUTPUT_FOLDER": TMP}, QgsProcessingContext())
    check("rejects folder without LAS/LAZ", not ok, msg)
    nocrs = os.path.join(TMP, "nocrs")
    os.makedirs(nocrs)
    shutil.copy(os.path.join(extdata, "nocrs.las"), nocrs)
    ok, msg = alg.checkParameterValues({"INPUT_FOLDER": nocrs, "OUTPUT_FOLDER": TMP}, QgsProcessingContext())
    check("rejects file without projected CRS", not ok and "nocrs.las" in msg, msg)

    # --- GUI defaults are the defaults of SegmentationParameters
    from dataclasses import fields as dataclass_fields
    defaults = SegmentationParameters()
    differing = {f.name: (alg.parameterDefinition(f.name.upper()).defaultValue(), getattr(defaults, f.name))
                 for f in dataclass_fields(SegmentationParameters)
                 if alg.parameterDefinition(f.name.upper()).defaultValue() != getattr(defaults, f.name)}
    check("GUI defaults = SegmentationParameters defaults", not differing, differing)

    # --- 1: defaults -> only the two GeoPackages, named after the input file
    out1 = os.path.join(TMP, "out1")
    res = run({"INPUT_FOLDER": single, "OUTPUT_FOLDER": out1})
    check("default output: only <name>_tree_tops.gpkg and <name>_crowns.gpkg",
          files_in(out1) == ["MixedConifer_crowns.gpkg", "MixedConifer_tree_tops.gpkg"], files_in(out1))
    check("no intermediate outputs returned", not (res["CHM"] or res["DTM"] or res["ECHM"] or res["NORMALIZED"]))
    wkb, fields, tops = features(res["TREE_TOPS"][0])
    zs = [r["height"] for _, r in tops]
    check("tree tops: points with treeID and height", QgsWkbTypes.geometryType(wkb) == QgsWkbTypes.PointGeometry and {"treeID", "height"} <= set(fields), (wkb, fields))
    check("tree tops: count and heights", len(tops) > 100 and min(zs) >= 2 and max(zs) < 45,
          f"{len(tops)} tops, height {min(zs):.1f}..{max(zs):.1f} m")
    wkb, fields, crowns = features(res["CROWNS"][0])
    check("crowns: polygons with treeID, height, area_m2", QgsWkbTypes.geometryType(wkb) == QgsWkbTypes.PolygonGeometry and
          {"treeID", "height", "area_m2"} <= set(fields), (wkb, fields))
    check("crowns: height of the tree top", all(r["height"] and r["height"] >= 2 for _, r in crowns))
    check("height rounded to 0.1 m in tree tops and crowns",
          all(abs(r["height"] * 10 - round(r["height"] * 10)) < 1e-9 for _, r in tops + crowns))
    crown_ids = [r["treeID"] for _, r in crowns]
    top_ids = {r["treeID"] for _, r in tops if r["treeID"]}
    check("crowns: one feature per tree, all with a tree top", len(crown_ids) == len(set(crown_ids))
          and set(crown_ids) <= top_ids and abs(len(crowns) - len(tops)) <= 0.05 * len(tops),
          f"{len(crowns)} crowns, {len(tops)} tops")
    check("tree IDs start at 1, all tops have an ID", min(top_ids) >= 1 and len(top_ids) == len(tops),
          f"min {min(top_ids)}")
    cell_area = SegmentationParameters().chm_resolution ** 2
    check("crowns: areas plausible (at least one CHM cell)",
          all(cell_area - 1e-6 <= r["area_m2"] < 1300 for _, r in crowns),
          f"{min(r['area_m2'] for _, r in crowns):.1f}..{max(r['area_m2'] for _, r in crowns):.1f} m2")
    tops_inside = sum(1 for g, r in tops if r["treeID"] and any(
        cr["treeID"] == r["treeID"] and cg.contains(g) for cg, cr in crowns))
    check("tree tops lie inside their crown", tops_inside >= 0.95 * len(top_ids), f"{tops_inside}/{len(top_ids)}")

    # --- 2: all intermediates in a separate folder
    out2 = os.path.join(TMP, "out2")
    inter = os.path.join(TMP, "intermediate")
    res2 = run({"INPUT_FOLDER": single, "OUTPUT_FOLDER": out2, "INTERMEDIATE_FOLDER": inter, "REMOVE_NOISE": True,
                "KEEP_CHM": True, "KEEP_DTM": True, "KEEP_ECHM": True, "KEEP_NORMALIZED": True})
    check("vectors in output folder", files_in(out2) == ["MixedConifer_crowns.gpkg", "MixedConifer_tree_tops.gpkg"],
          files_in(out2))
    check("intermediates in their folder", files_in(inter) ==
          ["MixedConifer_chm.tif", "MixedConifer_dtm.tif", "MixedConifer_echm.tif", "MixedConifer_normalized.laz"],
          files_in(inter))
    norm = res2["NORMALIZED"]
    check("normalized LAZ: no noise points", count_points(pylasr, norm, "Classification %in% 7 18") == 0)
    check("normalized LAZ: Z is height above ground", count_points(pylasr, norm, "Z < -1") == 0
          and count_points(pylasr, norm, "Classification == 2", "Z > 0.5") < 0.01 * count_points(pylasr, norm, "Classification == 2"))
    ids = raster_ids(pylasr, norm[0], TMP)
    _, _, crowns2 = features(res2["CROWNS"][0])
    check("normalized LAZ: treeIDs of the crowns", len(ids) > 100 and ids <= {r["treeID"] for _, r in crowns2},
          f"{len(ids)} IDs")

    # --- 3: noise removal and ground decimation reduce the points
    out3a, out3b = os.path.join(TMP, "out3a"), os.path.join(TMP, "out3b")
    base = {"INPUT_FOLDER": single, "KEEP_NORMALIZED": True, "THREADS": 2}
    na = run(dict(base, OUTPUT_FOLDER=out3a, REMOVE_NOISE=False, GROUND_DECIMATION=0))["NORMALIZED"]
    nb = run(dict(base, OUTPUT_FOLDER=out3b, REMOVE_NOISE=True, GROUND_DECIMATION=1.0))["NORMALIZED"]
    pa, pb = count_points(pylasr, na), count_points(pylasr, nb)
    ga, gb = count_points(pylasr, na, "Classification == 2"), count_points(pylasr, nb, "Classification == 2")
    check("ground decimation thins only ground", gb < ga and pa - pb >= ga - gb, f"ground {ga} -> {gb}, all {pa} -> {pb}")

    # --- 4: rerun while a result is open in QGIS -> clear message
    layer = QgsVectorLayer(res["TREE_TOPS"][0], "open", "ogr")
    try:
        run({"INPUT_FOLDER": single, "OUTPUT_FOLDER": out1})
        check("open output reported", False, "no error")
    except Exception as e:
        check("open output reported", "is in use" in str(e), str(e)[-80:])
    del layer

    # --- 5: without CSF / pit fill / smoothing (input already classified)
    out5 = os.path.join(TMP, "out5")
    classified = os.path.join(TMP, "classified")
    os.makedirs(classified)
    shutil.copy(norm[0], classified)
    res5 = run({"INPUT_FOLDER": classified, "OUTPUT_FOLDER": out5, "CLASSIFY_GROUND": False, "PIT_FILL": False,
                "SMOOTH": 0, "KEEP_ECHM": True})
    n5 = len(features(res5["TREE_TOPS"][0])[2])
    check("without enhancement: more tree tops, no eCHM", n5 > len(tops) and not res5["ECHM"],
          f"{n5} vs {len(tops)} tops")

    # --- 6: chunks and tiles give the same trees
    tile_stems = sorted(os.path.splitext(n)[0] for n in files_in(tiles))
    for name, params in (("chunks of 40 m", {"INPUT_FOLDER": single, "CHUNK": 40, "THREADS": 2}),
                         ("tiles", {"INPUT_FOLDER": tiles, "THREADS": 2})):
        r = run(dict(params, OUTPUT_FOLDER=os.path.join(TMP, name.replace(" ", "_"))))
        t = [row for path in r["TREE_TOPS"] for row in features(path)[2]]
        c = [row for path in r["CROWNS"] for row in features(path)[2]]
        ids_c = [x["treeID"] for _, x in c]
        ids_t = {x["treeID"] for _, x in t}
        check(f"{name}: same trees as one file, every crown has its tree top",
              abs(len(t) - len(tops)) <= 0.05 * len(tops) and abs(len(c) - len(crowns)) <= 0.05 * len(crowns)
              and len(ids_c) == len(set(ids_c)) and set(ids_c) <= ids_t,
              f"{len(t)} tops, {len(c)} crowns, {len(set(ids_c) - ids_t)} crowns without top "
              f"(one file: {len(tops)} tops, {len(crowns)} crowns)")

    # --- 7: several input files -> outputs per input file, named after it; chunks give the same
    tile_files = [os.path.join(tiles, n) for n in files_in(tiles) if n.endswith(".laz")]
    selected = sum(count_points(pylasr, tile_files, *f)
                   for f in extent_filters([read_las_header(p) for p in tile_files]))
    check("extent filters select every point exactly once (tiles share border points)",
          selected == count_points(pylasr, tile_files), f"{selected} of {count_points(pylasr, tile_files)}")
    counts = {}
    for name, chunk in (("tiles per file", 0), ("tiles per file with chunks", 30)):
        out7 = os.path.join(TMP, name.replace(" ", "_"))
        run({"INPUT_FOLDER": tiles, "OUTPUT_FOLDER": out7, "THREADS": 2, "CHUNK": chunk, "KEEP_CHM": True,
             "KEEP_DTM": True, "KEEP_ECHM": True, "KEEP_NORMALIZED": True})
        expected = sorted(f"{s}_{suffix}" for s in tile_stems for suffix in (
            "tree_tops.gpkg", "crowns.gpkg", "chm.tif", "dtm.tif", "echm.tif", "normalized.laz"))
        check(f"{name}: one set of outputs per input file", files_in(out7) == expected, files_in(out7))
        for stem in tile_stems:
            norm_points = count_points(pylasr, [os.path.join(out7, f"{stem}_normalized.laz")])
            in_points = count_points(pylasr, [os.path.join(tiles, f"{stem}.laz")])
            counts.setdefault(stem, norm_points)
            # Normalization at chunk borders and border points of neighbouring tiles differ slightly
            check(f"{name}: {stem}_normalized.laz has the points of {stem}",
                  0.9 * in_points < norm_points <= in_points + 50 and abs(counts[stem] - norm_points) <= 50,
                  f"{norm_points} points, input {in_points}, without chunks {counts[stem]}")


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
