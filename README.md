# ALS Trees Segmentation (QGIS plugin)

Individual tree segmentation of airborne laser scanning (ALS) point clouds in QGIS, using
[lasR](https://github.com/r-lidar/lasR) through its Python bindings **pylasr**.

![Result in QGIS: tree tops and crown polygons](docs/result.png)

## Workflow

All steps run in one lasR pass over the point clouds:

| # | Step | lasR stage | Option |
|---|---|---|---|
| 1 | Classify noise (isolated voxel filter) | `classify_with_ivf` | on/off (on) |
| 2 | Remove noise (classes 7 and 18) | `delete_points` | with 1 |
| – | Classify ground (Cloth Simulation Filter) | `classify_with_csf` | on/off (on) |
| 3 | Decimate the ground points (one per cell) | `sampling_pixel` on class 2 | cell size, 0 = off |
| 4 | Triangulate the ground points (TIN) | `triangulate` | |
| 5 | Rasterize the TIN (DTM) | `rasterize_triangulation` | only if the DTM is kept |
| 6 | Normalize the point cloud (Z = height above ground) | `transform_with` | |
| 7 | CHM: highest point per cell | `rasterize(max)` | resolution |
| 8 | CHM enhancement: pit filling (St-Onge 2008) | `pit_fill` | on/off (on) |
| 9 | Smooth the CHM (mean in a circular window) | `focal` | window in m, 0 = off |
| 10 | Tree tops: local maxima of the enhanced CHM | `local_maximum_raster` | window size, minimum height |
| 11 | Crowns: region growing (Dalponte & Coomes 2016) | `region_growing` | th_tree, th_seed, th_cr, max crown width |

Afterwards, the plugin writes the tree tops and crowns as GeoPackages, using GDAL/OGR.

## Requirements

- QGIS on **Windows**, 64-bit, with **Python 3.12 and GDAL 3.13**, e.g. QGIS 3.44 LTR from OSGeo4W.
  These are the versions available as
  [pylasr wheels](https://github.com/hajofuchs/pylasr-windows-wheels); other combinations need a
  new wheel there.
- Microsoft Visual C++ runtime (x64). The OSGeo4W/QGIS installers ship it; otherwise install the
  [Visual C++ Redistributable](https://aka.ms/vs/17/release/vc_redist.x64.exe).

## Installation

1. Download `als_trees_segmentation-<version>.zip` from the
   [releases](https://github.com/hajofuchs/qgis-als-trees-segmentation/releases).
2. In QGIS, go to **Plugins → Manage and Install Plugins → Install from ZIP** and select the file.
3. On first start, the message bar shows *"pylasr (lasR) is not installed yet"*. Click
   **Install pylasr…**, or use **Plugins → ALS Trees Segmentation → Install / update pylasr…**.
   - After you confirm, the plugin downloads the matching pylasr wheel (about 1 MB) from the
     pinned [pylasr-windows-wheels release](https://github.com/hajofuchs/pylasr-windows-wheels/releases/tag/lasR-0.22.0-2).
   - It checks the file's SHA256 and installs it into `<QGIS profile>/python/dependencies/`.
   - No restart is needed for the first installation.

## Usage

Open the tool from the **toolbar** (tree icon), **Plugins → ALS Trees Segmentation → ALS tree segmentation…**,
or the **Processing Toolbox** (*ALS trees segmentation → ALS tree segmentation*). Batch processing
and the graphical modeler work as for any Processing algorithm.

![Dialog](docs/dialog.png)

![Dialog, lower part: threads, chunks and outputs](docs/dialog_outputs.png)

| Parameter | Default | Meaning |
|---|---|---|
| Input folder with LAZ / COPC files | – | All `.laz` and `.copc.laz` files in the folder (not recursive), processed as one data set: adjacent tiles, same CRS |
| Classify and remove noise | no | Isolated voxel filter. Advanced: voxel size 5 m, minimum 6 points |
| Classify ground with CSF | no | Turn on if the files don't contain ground points (class 2) |
| Ground decimation (m) | 0.5 | Keeps one ground point per cell for a smaller TIN; 0 = all ground points |
| DTM resolution (m) | 1.0 | Only used if the DTM is kept |
| CHM resolution (m) | 0.5 | Cell size of the CHM and crowns |
| CHM enhancement: pit filling | yes | St-Onge (2008) |
| CHM smoothing window (m) | 1.5 | Diameter of the mean filter; 0 = off |
| Tree tops: window size (m) | 3 | Diameter of the moving window; smaller values find more and smaller trees |
| Tree tops: minimum height (m) | 2 | Lowest tree top |
| Region growing: th_tree (m) | 2 | Minimum height of crown cells |
| Region growing: th_seed | 0.45 | A cell joins a crown if its height > th_seed × tree top height |
| Region growing: th_cr | 0.55 | … and > th_cr × mean height of the crown |
| Region growing: max crown width (m) | 20 | Maximum crown diameter |
| Number of threads | 1 | See below |
| Chunk size (m) | 250 | 0 = whole files; > 0 cuts the data into square chunks |
| Output folder | temporary | Tree tops and crowns |
| Keep CHM / DTM / enhanced CHM / normalized point cloud | no | Intermediate products, otherwise deleted |
| Folder for intermediate products | output folder | Where kept intermediate products are written |

**Threads and chunks:**
- Without chunks, a single file is processed with all threads, and several files in parallel, one
  file per thread.
- With a chunk size, the chunks are processed in parallel. This needs less memory for large files.
- Tile and chunk borders are handled with a buffer. A tree crossing a border keeps a single ID.

### Outputs

Every output is written per input file and named after it: `<name>` is the input file name without
`.las` / `.laz` (`tile_1.laz` → `tile_1`, `tile_1.copc.laz` → `tile_1.copc`). Several input files
therefore don't overwrite each other's results.

| File | Content | Default |
|---|---|---|
| `<name>_tree_tops.gpkg` | Points; `treeID`, `height` = tree height (m) | always |
| `<name>_crowns.gpkg` | Polygons; `treeID`, `height` = tree height (m), `area_m2` | always |
| `<name>_chm.tif` | Canopy height model | optional |
| `<name>_dtm.tif` | Digital terrain model | optional |
| `<name>_echm.tif` | Enhanced CHM used for the detection (pit filled and/or smoothed) | optional |
| `<name>_normalized.laz` | Point cloud without noise, Z = height above ground, attribute `treeID` (0 = no tree) | optional |

- All files are still processed as one data set, with buffers across tile borders. `treeID` is the
  same in all outputs.
- A tree and its whole crown are written to the outputs of the file containing the tree top.
  Rasters are clipped to the extent of their input file.
- With chunks, the points of the normalized point clouds are assigned by the extent of the input
  files (a point on a border shared by two tiles goes to one of them).
- Two input files that would get the same `<name>` (e.g. `tile.las` and `tile.laz`) are rejected.
- The GeoPackages and the kept rasters are loaded into QGIS. The normalized point clouds are
  not, because QGIS indexes them when loading.
- Existing files with these names are replaced. If one of them is still loaded in QGIS, the run
  stops with a message; remove the layer or choose another folder.

Notes:
- Processing can't be canceled while lasR is running. Progress is reported per file or chunk.
- lasR's data structures are in-memory: for a very large file, set a chunk size.

## Development

```
als_trees_segmentation/          the plugin (copy or link into <profile>/python/plugins/)
  algorithm.py                   Processing algorithm (parameters, outputs, styling)
  segmentation.py                lasR pipeline and vector outputs, independent of the GUI
  pylasr_installer.py            download, verification and loading of pylasr
  plugin.py, provider.py         QGIS plugin and Processing provider
tests/test_algorithm.py          headless tests in QGIS's Python
scripts/gui_check.bat            runs the plugin in the QGIS application, saves docs/*.png
scripts/package.py               builds dist/als_trees_segmentation-<version>.zip
```

The tests use lasR's example data, e.g. from the `lasR` submodule of
[pylasr-windows-wheels](https://github.com/hajofuchs/pylasr-windows-wheels). They install pylasr
into a temporary folder, not into your profile. By default they use the pinned release; set
`ALS_TEST_WHEEL=<path to wheel>` to test an unreleased build.

```bat
C:\OSGeo4W\bin\python-qgis-ltr.bat tests\test_algorithm.py <path>\pylasr-windows-wheels\lasR\inst\extdata
scripts\gui_check.bat C:\OSGeo4W <path>\pylasr-windows-wheels\lasR\inst\extdata
python scripts\package.py
```

**Updating pylasr:**
1. Change `MANIFEST_URL` (and `MINIMUM_VERSION` if needed) in `pylasr_installer.py`.
2. Run the tests.
3. Raise `version` in `metadata.txt`.

## License

GPL-3.0 (see [LICENSE](LICENSE)), as lasR. lasR: Jean-Romain Roussel, [r-lidar](https://github.com/r-lidar/lasR).
