"""Tree segmentation pipeline with pylasr (lasR), independent of the QGIS GUI.

Pipeline (one pass over the input files):
  [CSF ground classification] -> TIN of ground points -> height above ground (HAG attribute)
  -> canopy height model (max HAG) -> [pit filling] -> tree tops (local maxima of the CHM)
  -> crowns (region growing) -> treeID attribute from the crowns raster -> LAZ output
"""

import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass

POINT_CLOUD_SUFFIXES = (".las", ".laz")


@dataclass
class SegmentationParameters:
    classify_ground: bool = True
    chm_resolution: float = 0.5
    pit_fill: bool = True
    window_size: float = 5.0
    min_height: float = 2.0
    th_tree: float = 2.0
    th_seed: float = 0.45
    th_cr: float = 0.55
    max_crown_width: float = 20.0
    write_point_cloud: bool = True
    threads: int = 1


@dataclass
class SegmentationOutputs:
    tree_tops: str
    crowns: str
    chm: str
    chm_filled: str
    point_clouds: list


def collect_input_files(files=(), folder=None):
    """LAS/LAZ files from a list and/or a folder (not recursive), without duplicates."""
    result = []
    for f in files or []:
        if f and f.lower().endswith(POINT_CLOUD_SUFFIXES):
            result.append(os.path.abspath(f))
    if folder:
        for name in sorted(os.listdir(folder)):
            path = os.path.join(folder, name)
            if os.path.isfile(path) and name.lower().endswith(POINT_CLOUD_SUFFIXES):
                result.append(os.path.abspath(path))
    unique = []
    for f in result:
        if os.path.normcase(f) not in {os.path.normcase(u) for u in unique}:
            unique.append(f)
    return unique


def _stem(path):
    name = os.path.basename(path)
    for suffix in (".copc.laz", ".laz", ".las"):
        if name.lower().endswith(suffix):
            return name[: -len(suffix)]
    return os.path.splitext(name)[0]


def output_paths(files, out_dir, params):
    return SegmentationOutputs(
        tree_tops=os.path.join(out_dir, "tree_tops.gpkg"),
        crowns=os.path.join(out_dir, "crowns.tif"),
        chm=os.path.join(out_dir, "chm.tif"),
        chm_filled=os.path.join(out_dir, "chm_filled.tif") if params.pit_fill else "",
        point_clouds=[os.path.join(out_dir, _stem(f) + "_segmented.laz") for f in files]
        if params.write_point_cloud else [],
    )


def build_pipeline(pylasr, out, params):
    o = out
    stages = []
    if params.classify_ground:
        stages.append(pylasr.classify_with_csf())
    tri = pylasr.triangulate(filter=["Classification == 2"])
    stages += [
        tri,
        pylasr.add_attribute("double", "HAG", "Height above ground"),
        pylasr.transform_with(tri, operation="-", store_in_attribute="HAG"),
    ]
    chm = pylasr.rasterize(params.chm_resolution, params.chm_resolution, ["HAG_max"], ofile=o.chm)
    stages.append(chm)
    surface = chm
    if params.pit_fill:
        surface = pylasr.pit_fill(chm, ofile=o.chm_filled)
        stages.append(surface)
    tops = pylasr.local_maximum_raster(surface, params.window_size, params.min_height, ofile=o.tree_tops)
    crowns = pylasr.region_growing(surface, tops, params.th_tree, params.th_seed, params.th_cr,
                                   params.max_crown_width, ofile=o.crowns)
    stages += [tops, crowns]
    if params.write_point_cloud:
        stages += [
            # Inputs may already contain a treeID attribute (e.g. a previous segmentation)
            pylasr.remove_attribute("treeID"),
            pylasr.add_attribute("int", "treeID", "Tree ID (0 = no tree)"),
            pylasr.transform_with(crowns, operation="=", store_in_attribute="treeID", bilinear=False),
            pylasr.write_las(os.path.join(os.path.dirname(o.crowns), "*_segmented.laz")),
        ]
    pipeline = stages[0]
    for stage in stages[1:]:
        pipeline = pipeline + stage
    return pipeline


def remove_existing(outputs):
    # chm_filled.tif too when pit filling is off, so no result of an earlier run is left behind
    chm_filled = outputs.chm_filled or os.path.join(os.path.dirname(outputs.chm), "chm_filled.tif")
    for path in [outputs.tree_tops, outputs.crowns, outputs.chm, chm_filled] + outputs.point_clouds:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except PermissionError:
                raise RuntimeError(
                    f"{path} is in use, probably loaded as a layer in QGIS. Remove the layer "
                    "or choose another output folder.") from None


def _set_band_name(path, name):
    if not path or not os.path.exists(path):
        return
    from osgeo import gdal
    ds = gdal.Open(path, gdal.GA_Update)
    if ds is not None:
        ds.GetRasterBand(1).SetDescription(name)
        ds = None


def run_segmentation(pylasr, files, out_dir, params, progress=None, log=None, poll_seconds=0.5):
    """Runs the pipeline. progress(percent) and log(message) are optional callbacks, called
    from the calling thread while lasR runs in a worker thread. Returns SegmentationOutputs."""
    if not files:
        raise ValueError("No LAS/LAZ input files")
    os.makedirs(out_dir, exist_ok=True)
    outputs = output_paths(files, out_dir, params)
    remove_existing(outputs)

    pipeline = build_pipeline(pylasr, outputs, params)
    threads = max(1, int(params.threads))
    if len(files) == 1:
        pipeline.set_concurrent_points_strategy(threads)
    else:
        pipeline.set_concurrent_files_strategy(threads)
    pipeline.set_verbose(False)
    pipeline.set_progress(False)
    pipeline.set_files(files)

    with tempfile.TemporaryDirectory(prefix="als_trees_") as tmp:
        config = os.path.join(tmp, "pipeline.json")
        progress_file = os.path.join(tmp, "progress.txt")
        log_file = os.path.join(tmp, "lasr.log")
        pipeline.write_json(config)
        with open(config, encoding="utf-8") as f:
            spec = json.load(f)
        spec["processing"]["progress_file"] = progress_file
        spec["processing"]["log_file"] = log_file
        with open(config, "w", encoding="utf-8") as f:
            json.dump(spec, f)

        result = {}

        def worker():
            try:
                result["value"] = pylasr.execute(config)
            except Exception as e:  # reported in the calling thread
                result["error"] = e

        thread = threading.Thread(target=worker, name="lasR", daemon=True)
        started = time.time()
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
    # lasR 0.22 names the bands after the CHM operator ("HAG_max") in all rasters
    _set_band_name(outputs.crowns, "treeID")
    for chm in (outputs.chm, outputs.chm_filled):
        _set_band_name(chm, "CHM")
    # lasR names the files after its chunk names, e.g. "x.copc_segmented.laz" for "x.copc.laz"
    outputs.point_clouds = sorted(
        os.path.join(out_dir, n) for n in os.listdir(out_dir)
        if n.endswith("_segmented.laz") and os.path.getmtime(os.path.join(out_dir, n)) >= started - 1
    ) if params.write_point_cloud else []
    return outputs
