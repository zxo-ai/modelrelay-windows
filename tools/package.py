"""Build an offline Windows x64 MSI from pinned upstream Python distributions."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ("3.14.10", "python-3.14.10-amd64.zip", "cc28026a650970cc1570bb127312f1f9634eb67abfe157ae6ca1acbbc627d091")
MSI_TOOL = ("3.12.10", "python-3.12.10-embed-amd64.zip", "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3")
PRODUCT_VERSION = "1.3.0"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(spec, cache):
    version, name, expected = spec
    target = cache / name
    if target.exists() and digest(target) == expected:
        return target
    with tempfile.NamedTemporaryFile(delete=False, dir=cache) as target_file:
        download = Path(target_file.name)
    try:
        with urlopen(f"https://www.python.org/ftp/python/{version}/{name}", timeout=120) as response, download.open("wb") as out:
            shutil.copyfileobj(response, out)
        if digest(download) != expected:
            raise RuntimeError(f"SHA-256 mismatch for {name}.")
        os.replace(download, target)
    finally:
        download.unlink(missing_ok=True)
    return target


def stage_runtime(archive, dest):
    dest.mkdir()
    # Tcl/Tk's script libraries are embedded in the vendor DLLs in this release.
    root_files = {"python.exe", "pythonw.exe", "python314.dll", "python3.dll", "LICENSE.txt",
                  "vcruntime140.dll", "vcruntime140_1.dll"}
    skip_packages = {"test", "idlelib", "ensurepip", "venv", "site-packages", "turtledemo", "lib2to3"}
    with ZipFile(archive) as source, ZipFile(dest / "python314.zip", "w", ZIP_DEFLATED) as stdlib:
        for item in source.infolist():
            path = Path(item.filename)
            if item.filename in root_files or (path.parent.as_posix() == "DLLs" and path.suffix.lower() in {".dll", ".pyd"}):
                (dest / path.name).write_bytes(source.read(item))
            elif len(path.parts) > 1 and path.parts[0] == "Lib" and path.parts[1] not in skip_packages:
                if path.suffix == ".py" and "test" not in path.parts and "tests" not in path.parts:
                    stdlib.writestr(path.relative_to("Lib").as_posix(), source.read(item))
    (dest / "python314._pth").write_text("python314.zip\n.\n../ModelRelay.pyz\n", encoding="ascii")


def build(output, cache):
    cache.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    runtime = fetch(RUNTIME, cache)
    toolchain = fetch(MSI_TOOL, cache)
    with tempfile.TemporaryDirectory(prefix="modelrelay-build-") as workspace:
        work = Path(workspace)
        stage = work / "app"
        stage.mkdir()
        stage_runtime(runtime, stage / "runtime")
        shutil.copyfile(ROOT / "assets" / "ModelRelay.ico", stage / "ModelRelay.ico")
        with ZipFile(stage / "ModelRelay.pyz", "w", ZIP_DEFLATED) as app:
            for item in sorted((ROOT / "src").glob("*.py")):
                app.write(item, item.name)
            app.write(ROOT / "src" / "feather-icons.png", "feather-icons.png")
            app.write(ROOT / "assets" / "Feather-LICENSE.txt", "Feather-LICENSE.txt")
        # Smoke-check just the packaged runtime and all application imports.
        py = stage / "runtime" / "python.exe"
        subprocess.run([py, "-c", "import tkinter, router, ui, providers, quota_reader, dispatcher, history, profiles; print('Runtime imports passed')"],
                       cwd=stage, check=True, timeout=45)
        build_python = work / "python-tools"
        with ZipFile(toolchain) as tools:
            tools.extractall(build_python)
        filename = f"ModelRelay-{PRODUCT_VERSION}-Windows-x64.msi"
        package = work / filename
        subprocess.run([build_python / "python.exe", ROOT / "tools" / "make_msi.py",
                        stage, package, PRODUCT_VERSION], check=True, timeout=180)
        destination = output / filename
        shutil.copy2(package, destination)
        checksum = digest(destination)
        (output / "SHA256SUMS.txt").write_text(f"{checksum}  {filename}\n", encoding="ascii")
        return destination


if __name__ == "__main__":
    if os.name != "nt":
        raise SystemExit("Use a Windows x64 build machine with Python 3.12 or newer.")
    print(build(ROOT / "artifacts", Path(os.environ["LOCALAPPDATA"]) / "ZXO" / "ModelRelay-Build"))
