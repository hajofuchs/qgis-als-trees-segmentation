"""Tree segmentation workflow with pylasr (lasR) and GDAL/OGR, independent of the QGIS GUI.

lasR pipeline, one pass over the input files:
   1. classify noise (isolated voxel filter)          optional
   2. remove noise (classes 7 and 18)                 optional
   -  classify ground (CSF)                           optional
   3. decimate the ground points                      optional
   4. triangulate the ground points (TIN)
   5. rasterize the TIN (DTM)
   6. normalize the point cloud (Z = height above ground)
   7. CHM: highest point per cell
   8. CHM enhancement, pit filling (St-Onge 2008)     optional
   9. smooth the CHM (focal mean)                      optional
  10. tree tops: local maxima of the enhanced CHM
  11. crowns: region growing (Dalponte & Coomes 2016)
Afterwards the tree tops and the crowns raster are converted into GeoPackages.
"""

import json
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field

INPUT_SUFFIXES = (".laz",)  # includes .copc.laz
NOISE_FILTER = "Classification %in% 7 18"
GROUND_FILTER = "Classification == 2"


@dataclass
class SegmentationParameters:
    remove_noise: bool = True
    noise_voxel_size: float = 5.0
    noise_min_points: int = 6
    classify_ground: bool = True
    ground_decimation: float = 0.5  # m, 0 = off
    dtm_resolution: float = 1.0
    chm_resolution: float = 0.5
    pit_fill: bool = True
    smooth: float = 1.0  # window diameter in m, 0 = off
    window_size: float = 5.0
    min_height: float = 2.0
    th_tree: float = 2.0
    th_seed: float = 0.45
    th_cr: float = 0.55
    max_crown_width: float = 20.0
    threads: int = 1
    chunk: float = 0.0  # m, 0 = whole files
    keep_chm: bool = False
    keep_dtm: bool = False
    keep_echm: bool = False
    keep_normalized: bool = False


@dataclass
class SegmentationOutputs:
    tree_tops: str
    crowns: str
    chm: str = ""
    dtm: str = ""
    echm: str = ""
    normalized: list = field(default_factory=list)
    n_trees: int = 0
    n_crowns: int = 0


def collect_input_files(folder):
    """LAZ and COPC files in a folder (not recursive)."""
    if not folder or not os.path.isdir(folder):
        return []
    return [os.path.abspath(os.path.join(folder, n)) for n in sorted(os.listdir(folder))
            if n.lower().endswith(INPUT_SUFFIXES) and os.path.isfile(os.path.join(folder, n))]


def build_pipeline(pylasr, params, work_dir, outputs):
    """Returns (pipeline, focal_size) where focal_size must be set in the JSON (see run_segmentation)."""
    stages = []
    if params.remove_noise:
        stages += [
            pylasr.classify_with_ivf(params.noise_voxel_size, int(params.noise_min_points), 18),
            pylasr.delete_points([NOISE_FILTER]),
        ]
    if params.classify_ground:
        stages.append(pylasr.classify_with_csf())
    if params.ground_decimation > 0:
        stages.append(pylasr.sampling_pixel(res=params.ground_decimation, filter=[GROUND_FILTER]))
    tri = pylasr.triangulate(filter=[GROUND_FILTER])
    stages.append(tri)
    if outputs.dtm:
        # Before normalizing: transform_with can remove points outside the TIN
        stages.append(pylasr.rasterize_triangulation(tri, params.dtm_resolution, outputs.dtm))
    stages.append(pylasr.transform_with(tri, operation="-"))
    chm = pylasr.rasterize(params.chm_resolution, params.chm_resolution, ["max"], ofile=outputs.chm)
    stages.append(chm)

    surface = chm
    enhancements = []
    if params.pit_fill:
        enhancements.append(lambda s, ofile: pylasr.pit_fill(s, ofile=ofile))
    if params.smooth > 0:
        # pylasr 0.22 binds the size as int; the exact value is set in the JSON afterwards
        enhancements.append(lambda s, ofile: pylasr.focal(s, max(1, round(params.smooth)), "mean", ofile))
    for i, make in enumerate(enhancements):
        last = i == len(enhancements) - 1
        surface = make(surface, outputs.echm if last else "")
        stages.append(surface)

    tops = pylasr.local_maximum_raster(surface, params.window_size, params.min_height,
                                       ofile=os.path.join(work_dir, "tops.gpkg"))
    crowns = pylasr.region_growing(surface, tops, params.th_tree, params.th_seed, params.th_cr,
                                   params.max_crown_width, ofile=os.path.join(work_dir, "crowns.tif"))
    stages += [tops, crowns]

    if params.keep_normalized:
        folder = os.path.dirname(outputs.normalized_pattern)
        stages += [
            pylasr.remove_attribute("treeID"),  # inputs may already contain one
            pylasr.add_attribute("int", "treeID", "Tree ID (0 = no tree)"),
            pylasr.transform_with(crowns, operation="=", store_in_attribute="treeID", bilinear=False),
            pylasr.write_las(os.path.join(folder, "*_normalized.laz")),
        ]

    pipeline = stages[0]
    for stage in stages[1:]:
        pipeline = pipeline + stage
    return pipeline, (params.smooth if params.smooth > 0 else None)


def _remove(path):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except PermissionError:
            raise RuntimeError(f"{path} is in use, probably loaded as a layer in QGIS. Remove the layer "
                               "or choose another output folder.") from None


def _execute(pylasr, pipeline, files, work_dir, focal_size, progress, log, poll_seconds):
    """Runs lasR in a worker thread; reports progress and log lines from the calling thread."""
    pipeline.set_files(files)
    config = os.path.join(work_dir, "pipeline.json")
    progress_file = os.path.join(work_dir, "progress.txt")
    log_file = os.path.join(work_dir, "lasr.log")
    pipeline.write_json(config)
    with open(config, encoding="utf-8") as f:
        spec = json.load(f)
    spec["processing"]["progress_file"] = progress_file
    spec["processing"]["log_file"] = log_file
    if focal_size is not None:
        for stage in spec["pipeline"]:
            if stage.get("algoname") == "focal":
                stage["size"] = float(focal_size)
    with open(config, "w", encoding="utf-8") as f:
        json.dump(spec, f)

    result = {}

    def worker():
        try:
            result["value"] = pylasr.execute(config)
        except Exception as e:  # reported in the calling thread
            result["error"] = e

    thread = threading.Thread(target=worker, name="lasR", daemon=True)
    thread.start()
    log_pos = 0
    while True:
        alive = thread.is_alive()
        if progress and os.path.exists(progress_file):
            try:
                with open(progress_file, encoding="utf-8") as f:
                    text = f.read().strip()
                if text:
                    progress(float(text))
            except (OSError, ValueError):
                pass
        if log and os.path.exists(log_file):
            try:
                with open(log_file, encoding="utf-8", errors="replace") as f:
                    f.seek(log_pos)
                    chunk = f.read()
                    log_pos = f.tell()
                for line in chunk.splitlines():
                    if line.strip():
                        log(line.strip())
            except OSError:
                pass
        if not alive:
            break
        time.sleep(poll_seconds)

    if "error" in result:
        raise RuntimeError(str(result["error"]))
    if not result.get("value", {}).get("success"):
        raise RuntimeError("lasR reported a failure")


def _set_band_name(path, name):
    from osgeo import gdal
    ds = gdal.Open(path, gdal.GA_Update)
    if ds is not None:
        ds.GetRasterBand(1).SetDescription(name)
        ds = None


def vectorize(tops_path, crowns_raster, tops_out, crowns_out):
    """Writes tree tops (points: treeID, Z) and crowns (polygons: treeID, Z, area_m2) as GeoPackages.
    Returns (number of tree tops, number of crowns, number of merged crown fragments)."""
    import numpy as np
    from osgeo import gdal, ogr, osr

    raster = gdal.Open(crowns_raster)
    band = raster.GetRasterBand(1)
    ids = band.ReadAsArray()
    nodata = band.GetNoDataValue()
    valid = ids > 0
    if nodata is not None:
        valid &= ids != nodata
    ids = np.where(valid, ids, 0).astype(np.int32)
    gt = raster.GetGeoTransform()
    srs = osr.SpatialReference()
    srs.ImportFromWkt(raster.GetProjection())
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    driver = ogr.GetDriverByName("GPKG")

    # Tree tops: lasR writes 3D points (Z = height) whose feature ID is the seed ID used in the
    # crowns raster (IDs start at 1 in the pylasr build used, consistent across chunks)
    heights = {}
    src = ogr.Open(tops_path)
    out = driver.CreateDataSource(tops_out)
    layer = out.CreateLayer("tree_tops", srs, ogr.wkbPoint, ["FID=fid"])
    layer.CreateField(ogr.FieldDefn("treeID", ogr.OFTInteger))
    layer.CreateField(ogr.FieldDefn("Z", ogr.OFTReal))
    n_tops = 0
    layer.StartTransaction()
    if src is not None and src.GetLayerCount() > 0:
        for feature in src.GetLayer(0):
            geom = feature.GetGeometryRef()
            if geom is None:
                continue
            tree_id = int(feature.GetFID())
            x, y, z = geom.GetX(), geom.GetY(), geom.GetZ()
            f = ogr.Feature(layer.GetLayerDefn())
            point = ogr.Geometry(ogr.wkbPoint)
            point.AddPoint_2D(x, y)
            f.SetGeometry(point)
            f.SetField("treeID", tree_id)
            f.SetField("Z", float(z))
            heights[tree_id] = float(z)
            layer.CreateFeature(f)
            n_tops += 1
    layer.CommitTransaction()
    src = None
    out = None

    # Crowns: polygonize the crowns raster, one (multi)polygon per tree ID
    mem = gdal.GetDriverByName("MEM").Create("", raster.RasterXSize, raster.RasterYSize, 2, gdal.GDT_Int32)
    mem.SetGeoTransform(gt)
    mem.SetProjection(raster.GetProjection())
    mem.GetRasterBand(1).WriteArray(ids)
    mem.GetRasterBand(2).WriteArray((ids > 0).astype(np.int32))
    tmp_ds = ogr.GetDriverByName("Memory").CreateDataSource("")  # keep referenced while the layer is used
    tmp_layer = tmp_ds.CreateLayer("p", srs, ogr.wkbPolygon)
    tmp_layer.CreateField(ogr.FieldDefn("treeID", ogr.OFTInteger))
    gdal.Polygonize(mem.GetRasterBand(1), mem.GetRasterBand(2), tmp_layer, 0, [])
    parts = {}
    for feature in tmp_layer:
        parts.setdefault(feature.GetField("treeID"), []).append(feature.GetGeometryRef().Clone())
    geoms = {}
    for tree_id, pieces in parts.items():
        geom = ogr.Geometry(ogr.wkbMultiPolygon)
        for piece in pieces:
            geom.AddGeometry(piece)
        geoms[tree_id] = geom.UnionCascaded() if len(pieces) > 1 else geom

    # A crown grown from a tree-top candidate in the buffer of a tile that no tile reports (rare,
    # small fragments at tile borders) is merged into the crown sharing the longest border with it
    merged = 0
    for orphan in [i for i in geoms if i not in heights]:
        geom = geoms[orphan]
        boundary = geom.Boundary()
        best, best_length = None, 0.0
        for tree_id, other in geoms.items():
            if tree_id == orphan or tree_id not in heights:
                continue
            a, b = geom.GetEnvelope(), other.GetEnvelope()
            if a[0] > b[1] or b[0] > a[1] or a[2] > b[3] or b[2] > a[3]:
                continue
            length = boundary.Intersection(other.Boundary()).Length()
            if length > best_length:
                best, best_length = tree_id, length
        if best is not None:
            geoms[best] = geoms[best].Union(geom)
            del geoms[orphan]
            merged += 1

    out = driver.CreateDataSource(crowns_out)
    layer = out.CreateLayer("crowns", srs, ogr.wkbMultiPolygon, ["FID=fid"])
    layer.CreateField(ogr.FieldDefn("treeID", ogr.OFTInteger))
    layer.CreateField(ogr.FieldDefn("Z", ogr.OFTReal))
    layer.CreateField(ogr.FieldDefn("area_m2", ogr.OFTReal))
    layer.StartTransaction()
    for tree_id in sorted(geoms):
        geom = ogr.ForceToMultiPolygon(geoms[tree_id])
        f = ogr.Feature(layer.GetLayerDefn())
        f.SetGeometry(geom)
        f.SetField("treeID", int(tree_id))
        if tree_id in heights:
            f.SetField("Z", float(heights[tree_id]))
        f.SetField("area_m2", geom.GetArea())
        layer.CreateFeature(f)
    layer.CommitTransaction()
    out = None
    return n_tops, len(geoms), merged


def run_segmentation(pylasr, files, out_dir, params, intermediate_dir=None, progress=None, log=None,
                     poll_seconds=0.5):
    """Runs the workflow. progress(percent) and log(message) are optional callbacks.
    Final vectors go to out_dir, kept intermediate products to intermediate_dir (default out_dir)."""
    if not files:
        raise ValueError("No LAZ/COPC input files")
    intermediate_dir = intermediate_dir or out_dir
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(intermediate_dir, exist_ok=True)

    outputs = SegmentationOutputs(
        tree_tops=os.path.join(out_dir, "tree_tops.gpkg"),
        crowns=os.path.join(out_dir, "crowns.gpkg"),
        chm=os.path.join(intermediate_dir, "chm.tif") if params.keep_chm else "",
        dtm=os.path.join(intermediate_dir, "dtm.tif") if params.keep_dtm else "",
        echm=os.path.join(intermediate_dir, "echm.tif")
        if params.keep_echm and (params.pit_fill or params.smooth > 0) else "",
    )
    outputs.normalized_pattern = os.path.join(intermediate_dir, "*_normalized.laz")
    for path in (outputs.tree_tops, outputs.crowns, outputs.chm, outputs.dtm, outputs.echm):
        _remove(path)
    if params.keep_echm and not outputs.echm and log:
        log("eCHM not written: neither pit filling nor smoothing is enabled (it would equal the CHM)")

    work_dir = tempfile.mkdtemp(prefix=".als_trees_", dir=out_dir)
    try:
        pipeline, focal_size = build_pipeline(pylasr, params, work_dir, outputs)
        threads = max(1, int(params.threads))
        if params.chunk > 0:
            pipeline.set_chunk(params.chunk)
        if len(files) == 1 and params.chunk <= 0:
            pipeline.set_concurrent_points_strategy(threads)
        else:
            pipeline.set_concurrent_files_strategy(threads)
        pipeline.set_verbose(False)
        pipeline.set_progress(False)

        started = time.time()
        scaled = (lambda p: progress(0.9 * p)) if progress else None
        _execute(pylasr, pipeline, files, work_dir, focal_size, scaled, log, poll_seconds)

        crowns_raster = os.path.join(work_dir, "crowns.tif")
        tops_raw = os.path.join(work_dir, "tops.gpkg")
        if not os.path.exists(crowns_raster):
            raise RuntimeError("lasR produced no crowns raster (no trees above the minimum height?)")
        outputs.n_trees, outputs.n_crowns, merged = vectorize(
            tops_raw, crowns_raster, outputs.tree_tops, outputs.crowns)
        if merged and log:
            log(f"{merged} crown fragment(s) at tile/chunk borders merged into the neighbouring crown")
        if progress:
            progress(100)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    for path, name in ((outputs.chm, "CHM"), (outputs.dtm, "DTM"), (outputs.echm, "eCHM")):
        if path and os.path.exists(path):
            _set_band_name(path, name)
    if params.keep_normalized:
        outputs.normalized = sorted(
            os.path.join(intermediate_dir, n) for n in os.listdir(intermediate_dir)
            if n.endswith("_normalized.laz") and os.path.getmtime(os.path.join(intermediate_dir, n)) >= started - 1)
    return outputs
