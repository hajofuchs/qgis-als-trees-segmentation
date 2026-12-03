"""Installs pylasr into the QGIS profile from https://github.com/hajofuchs/pylasr-windows-wheels.

The wheel matching QGIS's Python and GDAL version is selected from the release manifest,
downloaded through QGIS's network manager (proxy settings apply), verified (SHA256) and
extracted into <profile>/python/dependencies/pylasr-<version>. pip is not used: inside QGIS,
sys.executable is the QGIS application, not python.exe.
"""

import hashlib
import io
import json
import os
import re
import shutil
import sys
import zipfile

from qgis.core import QgsApplication, QgsBlockingNetworkRequest
from qgis.PyQt.QtCore import QUrl
from qgis.PyQt.QtNetwork import QNetworkRequest

# Pinned release: plugin and pylasr versions are tested together
MANIFEST_URL = "https://github.com/hajofuchs/pylasr-windows-wheels/releases/download/lasR-0.22.0-2/manifest.json"
# Oldest usable build: consistent tree IDs across chunks/tiles, IDs starting at 1
MINIMUM_VERSION = (0, 22, 0, 2)
REPOSITORY_URL = "https://github.com/hajofuchs/pylasr-windows-wheels"
VC_REDIST_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
PREFIX = "pylasr-"


class PylasrInstallError(RuntimeError):
    pass


def dependencies_dir():
    return os.path.join(QgsApplication.qgisSettingsDirPath(), "python", "dependencies")


def _version_key(folder):
    """'pylasr-0.22.0+gdal313.2' -> (0, 22, 0, 2); build number 1 if absent; unparsable names sort first."""
    match = re.match(re.escape(PREFIX) + r"(\d+(?:\.\d+)*)(?:\+gdal\d+(?:\.(\d+))?)?$", folder)
    if not match:
        return ()
    return tuple(int(x) for x in match.group(1).split(".")) + (int(match.group(2) or 1),)


def installed_versions():
    """Installed pylasr folders, newest first."""
    deps = dependencies_dir()
    if not os.path.isdir(deps):
        return []
    folders = [d for d in os.listdir(deps)
               if d.startswith(PREFIX) and not d.endswith(".partial") and os.path.isdir(os.path.join(deps, d))]
    return sorted(folders, key=_version_key, reverse=True)


def _remove_outdated(keep):
    """Deletes other pylasr folders. Folders whose .pyd is loaded by another QGIS instance are skipped."""
    deps = dependencies_dir()
    for folder in os.listdir(deps) if os.path.isdir(deps) else []:
        if folder.startswith(PREFIX) and folder != keep:
            shutil.rmtree(os.path.join(deps, folder), ignore_errors=True)


def _import_from(folder):
    path = os.path.join(dependencies_dir(), folder)
    if path not in sys.path:
        sys.path.insert(0, path)
    try:
        import pylasr
    except ImportError as e:
        raise PylasrInstallError(
            f"pylasr could not be loaded from {path} ({e}). If the Microsoft Visual C++ runtime is "
            f"missing, install the Visual C++ Redistributable: {VC_REDIST_URL}") from e
    return pylasr


def is_supported(version):
    """True for a pylasr version string ('0.22.0+gdal313.2') at least MINIMUM_VERSION."""
    return _version_key(PREFIX + version) >= MINIMUM_VERSION


def _check(module):
    if not is_supported(module.__version__):
        raise PylasrInstallError(
            f"pylasr {module.__version__} is too old for this plugin. Update it with Plugins > "
            "ALS Trees Segmentation > Install / update pylasr and restart QGIS.")
    return module


def load_pylasr():
    """Returns the pylasr module if a supported version is loaded or installed, otherwise None.
    No download. Raises PylasrInstallError if an unsupported version is already loaded."""
    if "pylasr" in sys.modules:
        return _check(sys.modules["pylasr"])
    versions = [v for v in installed_versions() if _version_key(v) >= MINIMUM_VERSION]
    if versions:
        _remove_outdated(keep=versions[0])
        return _import_from(versions[0])
    try:  # e.g. installed by other means
        import pylasr
    except ImportError:
        return None
    return _check(pylasr)


def _download(url):
    request = QNetworkRequest(QUrl(url))
    # GitHub release assets redirect to another host
    request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                         QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy)
    blocking = QgsBlockingNetworkRequest()
    if blocking.get(request, forceRefresh=True) != QgsBlockingNetworkRequest.ErrorCode.NoError:
        raise PylasrInstallError(f"Download failed: {url}\n{blocking.errorMessage()}")
    return bytes(blocking.reply().content())


def fetch_manifest(manifest_url=MANIFEST_URL):
    return json.loads(_download(manifest_url))


def select_wheel(manifest):
    from osgeo import gdal
    python = "%d.%d" % sys.version_info[:2]
    gdal_version = ".".join(gdal.__version__.split(".")[:2])
    for wheel in manifest["wheels"]:
        if wheel["python"] == python and wheel["gdal"] == gdal_version:
            return wheel
    available = ", ".join(f"Python {w['python']} / GDAL {w['gdal']}" for w in manifest["wheels"])
    raise PylasrInstallError(
        f"There is no pylasr build for this QGIS (Python {python}, GDAL {gdal_version}).\n"
        f"Available: {available}\nSee {REPOSITORY_URL}")


def install(wheel):
    """Downloads, verifies and extracts a manifest wheel entry. Returns the folder name."""
    if sys.platform != "win32":
        raise PylasrInstallError("The pylasr wheels are available for QGIS on Windows only.")
    folder = PREFIX + wheel["pylasr_version"]
    target = os.path.join(dependencies_dir(), folder)
    if not os.path.isdir(target):
        data = _download(wheel["url"])
        if hashlib.sha256(data).hexdigest() != wheel["sha256"]:
            raise PylasrInstallError(f"Checksum mismatch for {wheel['file']}")
        partial = target + ".partial"
        shutil.rmtree(partial, ignore_errors=True)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            z.extractall(partial)
        os.replace(partial, target)
    return folder


def activate(folder):
    """Imports pylasr from an installed folder. A different, already loaded pylasr stays active
    until QGIS is restarted; returns (module, restart_required)."""
    loaded = sys.modules.get("pylasr")
    if loaded is not None:
        restart = os.path.dirname(os.path.abspath(loaded.__file__)) != os.path.join(dependencies_dir(), folder)
        return loaded, restart
    return _import_from(folder), False
