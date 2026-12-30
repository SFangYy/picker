"""Prepare an untrimmed Picker RTLIL snapshot for subsequent formal jobs."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def prepare(rtl, top, destination):
    rtl = rtl.resolve()
    destination = destination.resolve()
    files = [s.strip() for s in (rtl / "filelist.txt").read_text().splitlines()
             if s.strip() and not s.lstrip().startswith(("#", "//"))]
    if not files:
        raise ValueError("No RTL sources in filelist.txt")
    yosys = shutil.which("yosys") or shutil.which("yowasp-yosys")
    if not yosys:
        raise ValueError("Install Yosys before preparing a snapshot")
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp)
        sources = stage / "sources"
        snapshot = stage / "snapshot"
        snapshot.mkdir()
        fingerprints = []
        for name in files:
            if Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError(f"Expected a relative RTL source path: {name}")
            path = sources / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(rtl / name, path)
            fingerprints.append([name, hashlib.sha256(path.read_bytes()).hexdigest()])
        exporter = Path(__file__).with_name("elaborate.py").resolve()
        with (snapshot / "elaboration.log").open("w") as log:
            result = subprocess.run([sys.executable, exporter, top, json.dumps(files), snapshot / "design.il"],
                                    cwd=sources, stdout=log, stderr=subprocess.STDOUT)
        if result.returncode:
            raise ValueError((snapshot / "elaboration.log").read_text()[-2000:])
        with (snapshot / "design.il").open("rb") as stream:
            netlist_hash = hashlib.file_digest(stream, "sha256").hexdigest()
        manifest = {"format": "picker-rtlil-v1", "top": top, "sources": fingerprints,
                    "yosys_version": subprocess.check_output([yosys, "-V"], text=True).strip(),
                    "exporter": hashlib.sha256(exporter.read_bytes()).hexdigest(), "sha256": netlist_hash}
        (snapshot / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        snapshot.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rtl", type=Path)
    parser.add_argument("top")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare(args.rtl, args.top, args.destination)
