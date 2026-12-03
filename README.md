# ALS Trees Segmentation (QGIS plugin)

Individual tree segmentation of airborne laser scanning (ALS) point clouds in QGIS, using
[lasR](https://github.com/r-lidar/lasR) through its Python bindings **pylasr**.

![Result in QGIS: tree tops over crowns](docs/result.png)

## Workflow

One pass over the input point clouds:

1. **Ground classification** with the Cloth Simulation Filter (CSF). Optional; without it, the
   input must already contain ground points (class 2).
2. **Height above ground**, interpolated from a TIN of the ground points.
3. **Canopy height model** (CHM): highest point per cell.
4. **Pit filling** of the CHM (optional).
5. **Tree tops**: local maxima of the CHM.
6. **Crowns**: region growing from the tree tops (Dalponte & Coomes 2016).
7. **Point cloud labelling**: each point gets the crown's ID as the attribute `treeID`.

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
   - After you confirm, the plugin downloads the pylasr wheel matching your QGIS (about 1 MB)
     from the pinned [pylasr-windows-wheels release](https://github.com/hajofuchs/pylasr-windows-wheels/releases/tag/lasR-0.22.0).
   - It checks the file's SHA256 and installs it into `<QGIS profile>/python/dependencies/`.
   - No restart is needed for the first installation.

![Install hint in the message bar](docs/install_hint.png)

## Usage

Open the tool from the **toolbar** (tree icon), **Plugins → ALS Trees Segmentation → ALS tree segmentation…**,
or the **Processing Toolbox** (*ALS trees segmentation → ALS tree segmentation*). Batch processing
and the graphical modeler work as for any Processing algorithm.

![Dialog](docs/dialog.png)

| Parameter | Default | Meaning |
|---|---|---|
| Input LAS/LAZ files | – | One or more point cloud files |
| Input folder | – | Folder with LAS/LAZ files (not recursive). Can be combined with the file list. |
| Classify ground with CSF | yes | Ground classification. Turn off if the files already contain class 2 |
| CHM resolution (m) | 0.5 | Cell size of the canopy height model and the crowns raster |
| Pit fill the CHM | yes | Removes pits and spikes in the CHM before detecting trees |
| Tree tops: window size (m) | 5 | Diameter of the moving window; smaller values find more and smaller trees |
| Tree tops: minimum height (m) | 2 | Lowest height above ground of a tree top |
| Region growing: th_tree (m) | 2 | Minimum height of crown cells |
| Region growing: th_seed | 0.45 | A cell joins a crown if its height > th_seed × tree top height |
| Region growing: th_cr | 0.55 | … and > th_cr × mean height of the crown |
| Region growing: max crown width (m) | 20 | Maximum crown diameter |
| Write segmented point cloud | yes | Writes `<input>_segmented.laz` with the attribute `treeID` |
| Number of threads | half of the CPU cores | See below |
| Output folder | temporary | Folder for all outputs |

**Several files** are processed as one data set: adjacent tiles with the same CRS. The rasters
and tree tops cover all files, and tile borders are handled with a buffer.

**Threads:**
- A single file is processed with all threads.
- Several files are processed in parallel, one file per thread. Memory use grows with the number
  of threads.

### Outputs

| File | Content | Loaded into QGIS |
|---|---|---|
| `tree_tops.gpkg` | Tree tops (points, Z = height above ground) | yes |
| `crowns.tif` | Tree ID per cell, 0 = no tree | yes, one random colour per tree |
| `chm_filled.tif` / `chm.tif` | Canopy height model (with / without pit filling) | yes |
| `<input>_segmented.laz` | Input points (original Z, ground classified by CSF if enabled) plus `HAG` (height above ground) and `treeID` | no; QGIS indexes large point clouds when loading |

Existing files with these names in the output folder are replaced. If one of them is still
loaded in QGIS, the run stops with a message; remove the layer or choose another folder.

Notes:
- Processing can't be canceled while lasR is running. Progress is reported per input file.
- lasR's own data structures are in-memory: a single very large file needs a lot of RAM. Split it
  into tiles first.

## Development

```
als_trees_segmentation/          the plugin (copy or link into <profile>/python/plugins/)
  algorithm.py                   Processing algorithm (parameters, outputs, styling)
  segmentation.py                lasR pipeline, independent of the GUI
  pylasr_installer.py            download, verification and loading of pylasr
  plugin.py, provider.py         QGIS plugin and Processing provider
tests/test_algorithm.py          headless tests in QGIS's Python
scripts/gui_check.bat            runs the plugin in the QGIS application, saves docs/*.png
scripts/package.py               builds dist/als_trees_segmentation-<version>.zip
```

The tests use lasR's example data, e.g. from the `lasR` submodule of
[pylasr-windows-wheels](https://github.com/hajofuchs/pylasr-windows-wheels). They install
pylasr from the release into a temporary folder, not into your profile:

```bat
C:\OSGeo4W\bin\python-qgis-ltr.bat tests\test_algorithm.py <path>\pylasr-windows-wheels\lasR\inst\extdata
scripts\gui_check.bat C:\OSGeo4W <path>\pylasr-windows-wheels\lasR\inst\extdata
python scripts\package.py
```

- **`test_algorithm.py`** checks:
  - one file, several tiles, and runs without CSF / pit fill;
  - that every point's `treeID` matches a crown;
  - band names and CRS;
  - the error message when an output is still loaded in QGIS.
- **`gui_check.bat`** uses a temporary QGIS profile. It loads the plugin, installs pylasr, opens
  the dialog, runs the algorithm with results loaded into the map, and exits QGIS normally.

**Updating pylasr:** change `MANIFEST_URL` in `pylasr_installer.py` to the new release, run the
tests, and raise `version` in `metadata.txt`.

## License

GPL-3.0 (see [LICENSE](LICENSE)), as lasR. lasR: Jean-Romain Roussel, [r-lidar](https://github.com/r-lidar/lasR).
