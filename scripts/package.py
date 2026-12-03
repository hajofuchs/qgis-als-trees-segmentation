"""Packages the plugin as dist/als_trees_segmentation-<version>.zip for "Install from ZIP" or plugins.qgis.org.

  python scripts/package.py
"""

import configparser
import os
import sys
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = "als_trees_segmentation"


def main():
    source = os.path.join(REPO, PLUGIN)
    meta = configparser.ConfigParser()
    meta.read(os.path.join(source, "metadata.txt"), encoding="utf-8")
    version = meta["general"]["version"]
    os.makedirs(os.path.join(REPO, "dist"), exist_ok=True)
    target = os.path.join(REPO, "dist", f"{PLUGIN}-{version}.zip")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, files in os.walk(source):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in sorted(files):
                if name.endswith((".pyc", ".pyo")):
                    continue
                path = os.path.join(root, name)
                z.write(path, os.path.join(PLUGIN, os.path.relpath(path, source)))
        z.write(os.path.join(REPO, "LICENSE"), os.path.join(PLUGIN, "LICENSE"))
    print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
