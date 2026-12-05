"""Tree segmentation workflow with pylasr (lasR) and GDAL/OGR, independent of the QGIS GUI.

lasR pipeline, one pass over the input files:
   1. classify noise (isolated voxel filter)          optional
   2. remove noise (classes 7 and 18)                 optional
   3. classify ground (cloth simulation filtering)    optional
   4. decimate the ground points                      optional
   5. triangulate the ground points (TIN)
   6. rasterize the TIN (DTM)
   7. normalize the point cloud (Z = height above ground)
   8. CHM: highest point per cell
   9. CHM enhancement, pit filling (St-Onge 2008)     optional
  10. smooth the CHM (focal mean)                     optional
  11. tree tops: local maxima of the enhanced CHM
  12. crowns: region growing (Dalponte & Coomes 2016)
Afterwards the tree tops and the crowns raster are converted into GeoPackages.

All files are processed as one data set (buffers across tile borders), but every output is
written per input file and named after it: <name>_tree_tops.gpkg, <name>_crowns.gpkg,
<name>_chm.tif, <name>_dtm.tif, <name>_echm.tif and <name>_normalized.laz, where <name> is the
input file name without .las/.laz (tile.copc.laz -> tile.copc). Rasters are clipped to the extent
of the input file; a tree and its whole crown belong to the file containing the tree top. With
chunks, the points of the normalized point clouds are assigned by the extent of the input files.
"""

import json
import math
import os
import shutil
import struct
import tempfile
import threading
import time
from dataclasses import dataclass, field

INPUT_SUFFIXES = (".laz",".las")  # includes .copc.laz
NOISE_FILTER = "Classification %in% 7 18"
GROUND_FILTER = "Classification == 2"


@dataclass
class SegmentationParameters:
    remove_noise: bool = False
    noise_voxel_size: float = 5.0
    noise_min_points: int = 6
    classify_ground: bool = False
    ground_decimation: float = 0.5  # [meters], 0 = off
    dtm_resolution: float = 1.0
    chm_resolution: float = 0.5
    pit_fill: bool = True
    smooth: float = 1.5  # window diameter in [meters], 0 = off
    window_size: float = 3.0
    min_height: float = 2.0
    th_tree: float = 2.0
    th_seed: float = 0.45
    th_cr: float = 0.55
    max_crown_width: float = 20.0
    threads: int = 1
    chunk: float = 250.0  # chunk size in [meters], 0 = whole files
    keep_chm: bool = False
    keep_dtm: bool = False
    keep_echm: bool = False
    keep_normalized: bool = False


@dataclass
class SegmentationOutputs:
    """Output paths, one entry per input file (in input order) for each written product."""
    tree_tops: list = field(default_factory=list)
    crowns: list = field(default_factory=list)
    chm: list = field(default_factory=list)
    dtm: list = field(default_factory=list)
    echm: list = field(default_factory=list)
    normalized: list = field(default_factory=list)
    n_trees: int = 0
    n_crowns: int = 0


def collect_input_files(folder):
    """LAZ and COPC files in a folder (not recursive)."""
    if not folder or not os.path.isdir(folder):
        return []
    return [os.path.abspath(os.path.join(folder, n)) for n in sorted(os.listdir(folder))
            if n.lower().endswith(INPUT_SUFFIXES) and os.path.isfile(os.path.join(folder, n))]


def output_stem(path):
    """Name part of the outputs of an input file: file name without .las/.laz (like lasR's '*')."""
    return os.path.splitext(os.path.basename(path))[0]


def duplicate_stems(files):
    """Output name parts shared by several input files (e.g. tile.las and tile.laz)."""
    seen, duplicates = set(), set()
    for path in files:
        stem = output_stem(path).lower()
        (duplicates if stem in seen else seen).add(stem)
    return sorted(duplicates)


def read_las_header(path):
    """(xmin, ymin, xmax, ymax, x scale, y scale) from the LAS header (uncompressed in LAZ/COPC)."""
    with open(path, "rb") as f:
        header = f.read(211)
    if len(header) < 211 or header[:4] != b"LASF":
        raise RuntimeError(f"Not a LAS/LAZ file: {path}")
    scale_x, scale_y = struct.unpack_from("<2d", header, 131)
    max_x, min_x, max_y, min_y = struct.unpack_from("<4d", header, 179)
    return min_x, min_y, max_x, max_y, abs(scale_x), abs(scale_y)


def read_las_bounds(path):
    """(xmin, ymin, xmax, ymax) from the LAS header, widened by half a coordinate unit."""
    x0, y0, x1, y1, sx, sy = read_las_header(path)
    return x0 - sx / 2, y0 - sy / 2, x1 + sx / 2, y1 + sy / 2


def extent_filters(headers):
    """lasR filters selecting the points of each file by its extent (read_las_header per file).
    Tiles often share their border points; a point on a border shared with another file
    (max of this file == min of the other) is selected for the other file only."""
    filters = []
    for i, (x0, y0, x1, y1, sx, sy) in enumerate(headers):
        others = [h for j, h in enumerate(headers) if j != i]
        shares_x = any(abs(o[0] - x1) <= sx / 2 and o[1] <= y1 and o[3] >= y0 for o in others)
        shares_y = any(abs(o[1] - y1) <= sy / 2 and o[0] <= x1 and o[2] >= x0 for o in others)
        filters.append([
            f"X >= {x0 - sx / 2!r}",
            f"X < {x1 - sx / 2!r}" if shares_x else f"X <= {x1 + sx / 2!r}",
            f"Y >= {y0 - sy / 2!r}",
            f"Y < {y1 - sy / 2!r}" if shares_y else f"Y <= {y1 + sy / 2!r}",
        ])
    return filters


def file_index(x, y, bounds):
    """Index of the first extent containing (x, y), otherwise of the nearest extent."""
    best, best_distance = 0, math.inf
    for i, (x0, y0, x1, y1) in enumerate(bounds):
        dx = max(x0 - x, 0.0, x - x1)
        dy = max(y0 - y, 0.0, y - y1)
        distance = dx * dx + dy * dy
        if distance == 0:
            return i
        if distance < best_distance:
            best, best_distance = i, distance
    return best


def clip_raster(src_path, dst_path, bounds):
    """Writes the cells of a raster that cover bounds (snapped outwards to the grid)."""
    from osgeo import gdal
    src = gdal.Open(src_path)
    gt = src.GetGeoTransform()
    x0, y0, x1, y1 = bounds
    col0 = max(0, int(math.floor((x0 - gt[0]) / gt[1])))
    col1 = min(src.RasterXSize, int(math.floor((x1 - gt[0]) / gt[1])) + 1)
    row0 = max(0, int(math.floor((y1 - gt[3]) / gt[5])))
    row1 = min(src.RasterYSize, int(math.floor((y0 - gt[3]) / gt[5])) + 1)
    if col1 <= col0 or row1 <= row0:
        return False
    gdal.Translate(dst_path, src, srcWin=[col0, row0, col1 - col0, row1 - row0],
                   creationOptions=["COMPRESS=DEFLATE", "TILED=YES"])
    return True


def build_pipeline(pylasr, params, work_dir, merged, normalized):
    """merged: paths of the merged rasters ('chm', 'dtm', 'echm'; '' = not written).
    normalized: '' = no normalized point clouds; a path with '*' = one file per input file (lasR
    replaces '*' by the input file name; without chunks only); or a list of (path, filters), one
    writer per input file."""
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
    if merged["dtm"]:
        # Before normalizing: transform_with can remove points outside the TIN
        stages.append(pylasr.rasterize_triangulation(tri, params.dtm_resolution, merged["dtm"]))
    stages.append(pylasr.transform_with(tri, operation="-"))
    chm = pylasr.rasterize(params.chm_resolution, params.chm_resolution, ["max"], ofile=merged["chm"])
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
        surface = make(surface, merged["echm"] if last else "")
        stages.append(surface)

    tops = pylasr.local_maximum_raster(surface, params.window_size, params.min_height,
                                       ofile=os.path.join(work_dir, "tops.gpkg"))
    crowns = pylasr.region_growing(surface, tops, params.th_tree, params.th_seed, params.th_cr,
                                   params.max_crown_width, ofile=os.path.join(work_dir, "crowns.tif"))
    stages += [tops, crowns]

    if normalized:
        stages += [
            pylasr.remove_attribute("treeID"),  # inputs may already contain one
            pylasr.add_attribute("int", "treeID", "Tree ID (0 = no tree)"),
            pylasr.transform_with(crowns, operation="=", store_in_attribute="treeID", bilinear=False),
        ]
        if isinstance(normalized, str):
            stages.append(pylasr.write_las(normalized))
        else:
            # With chunks '*' would give one file per chunk. One writer per input file without '*'
            # (lasR merges all chunks into one file), its extent filter selects the points
            for path, extent in normalized:
                stages.append(pylasr.write_las(path, filter=extent))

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


def vectorize(tops_path, crowns_raster, bounds, targets):
    """Writes tree tops (points: treeID, height) and crowns (polygons: treeID, height, area_m2) as
    GeoPackages, one pair per input file. bounds: extent per input file; targets: (tops path,
    crowns path) per input file. A tree belongs to the file containing its tree top.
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
    tops = {}
    src = ogr.Open(tops_path)
    if src is not None and src.GetLayerCount() > 0:
        for feature in src.GetLayer(0):
            geom = feature.GetGeometryRef()
            if geom is not None:
                # Tree height in m, rounded to 0.1 m for tree tops and crowns
                tops[int(feature.GetFID())] = (geom.GetX(), geom.GetY(), round(float(geom.GetZ()), 1))
    src = None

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
    for orphan in [i for i in geoms if i not in tops]:
        geom = geoms[orphan]
        boundary = geom.Boundary()
        best, best_length = None, 0.0
        for tree_id, other in geoms.items():
            if tree_id == orphan or tree_id not in tops:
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

    def owner(tree_id):
        if tree_id in tops:
            x, y, _ = tops[tree_id]
        else:
            centroid = geoms[tree_id].Centroid()
            x, y = centroid.GetX(), centroid.GetY()
        return file_index(x, y, bounds)

    top_ids = [[] for _ in targets]
    crown_ids = [[] for _ in targets]
    for tree_id in sorted(tops):
        top_ids[owner(tree_id)].append(tree_id)
    for tree_id in sorted(geoms):
        crown_ids[owner(tree_id)].append(tree_id)

    for (tops_out, crowns_out), file_tops, file_crowns in zip(targets, top_ids, crown_ids):
        out = driver.CreateDataSource(tops_out)
        layer = out.CreateLayer("tree_tops", srs, ogr.wkbPoint, ["FID=fid"])
        layer.CreateField(ogr.FieldDefn("treeID", ogr.OFTInteger))
        layer.CreateField(ogr.FieldDefn("height", ogr.OFTReal))
        layer.StartTransaction()
        for tree_id in file_tops:
            x, y, z = tops[tree_id]
            f = ogr.Feature(layer.GetLayerDefn())
            point = ogr.Geometry(ogr.wkbPoint)
            point.AddPoint_2D(x, y)
            f.SetGeometry(point)
            f.SetField("treeID", tree_id)
            f.SetField("height", z)
            layer.CreateFeature(f)
        layer.CommitTransaction()
        out = None

        out = driver.CreateDataSource(crowns_out)
        layer = out.CreateLayer("crowns", srs, ogr.wkbMultiPolygon, ["FID=fid"])
        layer.CreateField(ogr.FieldDefn("treeID", ogr.OFTInteger))
        layer.CreateField(ogr.FieldDefn("height", ogr.OFTReal))
        layer.CreateField(ogr.FieldDefn("area_m2", ogr.OFTReal))
        layer.StartTransaction()
        for tree_id in file_crowns:
            geom = ogr.ForceToMultiPolygon(geoms[tree_id])
            f = ogr.Feature(layer.GetLayerDefn())
            f.SetGeometry(geom)
            f.SetField("treeID", int(tree_id))
            if tree_id in tops:
                f.SetField("height", tops[tree_id][2])
            f.SetField("area_m2", geom.GetArea())
            layer.CreateFeature(f)
        layer.CommitTransaction()
        out = None
    return len(tops), len(geoms), merged


def run_segmentation(pylasr, files, out_dir, params, intermediate_dir=None, progress=None, log=None,
                     poll_seconds=0.5):
    """Runs the workflow. progress(percent) and log(message) are optional callbacks.
    Final vectors go to out_dir, kept intermediate products to intermediate_dir (default out_dir),
    each named after its input file (see module docstring)."""
    if not files:
        raise ValueError("No LAZ/COPC input files")
    duplicates = duplicate_stems(files)
    if duplicates:
        raise ValueError("Several input files would get the same output names: " + ", ".join(duplicates))
    intermediate_dir = intermediate_dir or out_dir
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(intermediate_dir, exist_ok=True)

    stems = [output_stem(f) for f in files]
    bounds = [read_las_bounds(f) for f in files]
    keep_echm = params.keep_echm and (params.pit_fill or params.smooth > 0)
    if params.keep_echm and not keep_echm and log:
        log("eCHM not written: neither pit filling nor smoothing is enabled (it would equal the CHM)")

    def targets(folder, suffix, enabled=True):
        return [os.path.join(folder, f"{stem}_{suffix}") for stem in stems] if enabled else []

    tops_targets = targets(out_dir, "tree_tops.gpkg")
    crowns_targets = targets(out_dir, "crowns.gpkg")
    raster_targets = {
        "chm": targets(intermediate_dir, "chm.tif", params.keep_chm),
        "dtm": targets(intermediate_dir, "dtm.tif", params.keep_dtm),
        "echm": targets(intermediate_dir, "echm.tif", keep_echm),
    }
    normalized_targets = targets(intermediate_dir, "normalized.laz", params.keep_normalized)
    for path in tops_targets + crowns_targets + normalized_targets + sum(raster_targets.values(), []):
        _remove(path)

    outputs = SegmentationOutputs()
    work_dir = tempfile.mkdtemp(prefix=".als_trees_", dir=out_dir)
    try:
        # Rasters are written once for the whole data set and clipped per input file afterwards
        merged_rasters = {name: os.path.join(work_dir, f"{name}.tif") if paths else ""
                          for name, paths in raster_targets.items()}
        if not normalized_targets:
            normalized = ""
        elif params.chunk > 0:
            normalized = list(zip(normalized_targets, extent_filters([read_las_header(f) for f in files])))
        else:
            normalized = os.path.join(intermediate_dir, "*_normalized.laz")
        pipeline, focal_size = build_pipeline(pylasr, params, work_dir, merged_rasters, normalized)
        threads = max(1, int(params.threads))
        if params.chunk > 0:
            pipeline.set_chunk(params.chunk)
        if len(files) == 1 and params.chunk <= 0:
            pipeline.set_concurrent_points_strategy(threads)
        else:
            pipeline.set_concurrent_files_strategy(threads)
        pipeline.set_verbose(False)
        pipeline.set_progress(False)

        scaled = (lambda p: progress(0.9 * p)) if progress else None
        _execute(pylasr, pipeline, files, work_dir, focal_size, scaled, log, poll_seconds)

        crowns_raster = os.path.join(work_dir, "crowns.tif")
        tops_raw = os.path.join(work_dir, "tops.gpkg")
        if not os.path.exists(crowns_raster):
            raise RuntimeError("lasR produced no crowns raster (no trees above the minimum height?)")
        outputs.n_trees, outputs.n_crowns, merged = vectorize(
            tops_raw, crowns_raster, bounds, list(zip(tops_targets, crowns_targets)))
        outputs.tree_tops, outputs.crowns = tops_targets, crowns_targets
        if merged and log:
            log(f"{merged} crown fragment(s) at tile/chunk borders merged into the neighbouring crown")

        for name, band_name in (("chm", "CHM"), ("dtm", "DTM"), ("echm", "eCHM")):
            source = merged_rasters[name]
            if not source or not os.path.exists(source):
                continue
            for path, extent in zip(raster_targets[name], bounds):
                if clip_raster(source, path, extent):
                    _set_band_name(path, band_name)
                    getattr(outputs, name).append(path)
        if progress:
            progress(100)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    outputs.normalized = [path for path in normalized_targets if os.path.exists(path)]
    return outputs
