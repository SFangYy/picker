"""Run a native SymbiYosys job from a Picker Python DUT package."""
from pathlib import Path
import shutil
import subprocess


def run_sby(config, workdir, task=None):
    """Run a standard single SBY task. Return its native status and keep all artifacts."""
    config, workdir = Path(config).resolve(), Path(workdir).resolve()
    if shutil.which("sby"):
        command = ["sby"]
    elif shutil.which("yowasp-sby"):
        command = ["yowasp-sby", "--yosys", "yowasp-yosys", "--smtbmc", "yowasp-yosys-smtbmc",
                   "--witness", "yowasp-yosys-witness"]
    else:
        raise RuntimeError("install SymbiYosys (sby) or yowasp-yosys to use the SBY backend")
    if workdir.exists():
        raise FileExistsError(f"SBY work directory already exists: {workdir}")
    workdir.parent.mkdir(parents=True, exist_ok=True)
    log = workdir.parent / (workdir.name + ".log")
    with log.open("x") as out:
        proc = subprocess.run([*command, "-d", str(workdir), config.name, *([task] if task else [])],
                              cwd=config.parent, stdout=out, stderr=subprocess.STDOUT)
    status_file = workdir / "status"
    words = status_file.read_text().split() if status_file.is_file() else []
    if not words or words[0] not in {"PASS", "FAIL", "UNKNOWN", "TIMEOUT"}:
        raise RuntimeError(f"SBY could not complete the task (exit {proc.returncode}): {log}")
    return words[0]
