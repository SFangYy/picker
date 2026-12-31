"""Package an elaborated design as a property-free uClean WordModel."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile


def digest(path):
    sha256 = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def tcl_string(value):
    return (
        '"'
        + re.sub(r'([\\"$\[\]])', r"\\\1", str(value))
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        + '"'
    )


def elaborate(yosys, top, sources, params, defines, include_dirs, root, stage):
    hierarchy = ["hierarchy", "-check", "-top", top]
    for param in params:
        name, _, value = param.partition("=")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or not re.fullmatch(
            r"[-+\w'?.]+|\"[^\"\r\n;]*\"", value
        ):
            raise ValueError(f"Expected an evaluated RTL parameter NAME=VALUE: {param}")
        hierarchy.extend(["-chparam", name, value])
    steps = [
        [
            "read_verilog",
            "-sv",
            "-defer",
            "-nosynthesis",
            *("-I" + path for path in include_dirs),
            *("./" + str(path.relative_to(root)) for path in sources),
        ],
        hierarchy,
        ["proc", "-noopt"],
        ["flatten", "-noscopeinfo"],
        ["chformal", "-remove"],
        ["write_rtlil", stage / "design.il"],
        ["write_json", stage / "source-map.json"],
    ]
    script = stage / "elaborate.tcl"
    script.write_text(
        "".join("yosys " + " ".join(map(tcl_string, step)) + "\n" for step in steps),
        encoding="utf-8",
    )
    subprocess.run(
        [
            yosys,
            "-Qq",
            *(f"-D{define}" if "=" in define else f"-D{define}=" for define in defines),
            "-E",
            stage / "dependencies.d",
            "-c",
            script,
        ],
        cwd=root,
        check=True,
    )
    # Use the actual input files opened by the preprocessor, including
    # transitive includes. Yosys escapes spaces in Make syntax.
    _, separator, inputs = (stage / "dependencies.d").read_text().partition(": ")
    if not separator:
        raise ValueError("Could not read the Yosys dependency list")
    paths = set(sources) | {(root / name).resolve() for name in shlex.split(inputs)}
    return sorted(os.path.relpath(path, root) for path in paths if path != script)


def fingerprint(inputs, root, dependencies):
    files = [{"path": name, "sha256": digest(root / name)} for name in dependencies]
    build = {**inputs, "dependencies": files}
    return hashlib.sha256(json.dumps(build, sort_keys=True).encode()).hexdigest(), build


def cached_export(target, inputs, root):
    try:
        manifest = json.loads((target / "uclean-export.json").read_text())
        dependencies = [file["path"] for file in manifest["build"]["dependencies"]]
        key, _ = fingerprint(inputs, root, dependencies)
        if (
            key == manifest["build_fingerprint"]
            and all(
                digest(target / manifest[name]["path"]) == manifest[name]["sha256"]
                for name in ("snapshot", "source_map")
            )
            and (target / manifest["model"] / "model.ir.json").is_file()
            and (target / manifest["model"] / "manifest.json").is_file()
        ):
            return manifest
    except (ValueError, OSError, KeyError, TypeError):
        pass  # Missing or incomplete artifacts are rebuilt.


def infer_clock(stage, top, yosys, mapping):
    if not yosys:
        text = (stage / "design.fir").read_text(encoding="utf-8")
        modules = re.split(
            r"^\s*(?:module|extmodule)\s+(\w+)\s*:", text, flags=re.MULTILINE
        )
        ports = dict(zip(modules[1::2], modules[2::2])).get(top, "")
        candidates = re.findall(r"^\s*input\s+(\w+)\s*:\s*Clock\b", ports, re.MULTILINE)
    else:
        module = json.loads(mapping.read_text())["modules"][top]
        clocks = {
            tuple(cell["connections"]["CLK"])
            for cell in module["cells"].values()
            if "CLK" in cell["connections"] and cell["type"].startswith("$")
        }
        candidates = [
            name
            for name, port in module["ports"].items()
            if port["direction"] == "input"
            and len(port["bits"]) == 1
            and clocks == {tuple(port["bits"])}
        ]
    return candidates[0] if len(candidates) == 1 else None


def export(
    top,
    sources,
    target,
    *,
    picker_version,
    clock=None,
    params=(),
    defines=(),
    source_map=None,
    evaluated_params=None,
    include_dirs=(),
):
    sources = [Path(path).resolve(strict=True) for path in sources]
    extensions = {path.suffix.lower() for path in sources}
    rtlil = len(sources) == 1 and extensions <= {".il", ".rtlil"}
    firrtl = len(sources) == 1 and extensions == {".fir"}
    if not sources or (not (rtlil or firrtl) and not extensions <= {".sv", ".v"}):
        raise ValueError(
            "Expected SystemVerilog sources, one RTLIL snapshot, or one Low FIRRTL circuit"
        )
    if (rtlil or firrtl) and (params or defines):
        raise ValueError(
            "RTL parameters and macros must be applied before snapshot export"
        )
    if source_map is not None and not (rtlil or firrtl):
        raise ValueError("Supply an existing source map only with a snapshot")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", top):
        raise ValueError("Expected a simple RTL top name")
    uclean = shutil.which("uclean")
    if not uclean:
        raise ValueError(
            "Install uClean and put 'uclean' on PATH for --formal-backend uclean"
        )
    yosys = None if firrtl else shutil.which("yosys")
    if not firrtl and not yosys:
        raise ValueError(
            "Install Yosys and put 'yosys' on PATH for SystemVerilog or RTLIL export"
        )
    versions = {
        "picker": picker_version,
        "yosys": subprocess.check_output([yosys, "-V"], text=True).strip()
        if yosys
        else None,
        "uclean": subprocess.check_output([uclean, "--version"], text=True).strip(),
    }
    target = Path(target).resolve()
    target.mkdir(parents=True, exist_ok=True)
    root = Path(os.path.commonpath([path.parent for path in sources]))
    if (rtlil or firrtl) and source_map is None:
        source = sources[0]
        source_map = next(
            (
                sidecar
                for sidecar in (
                    source.with_suffix(".sources.json"),
                    source.with_name("source-map.json"),
                )
                if sidecar.is_file()
            ),
            None,
        )
    map_input = (
        os.path.relpath(Path(source_map).resolve(strict=True), root)
        if source_map
        else None
    )
    inputs = {
        "schema_version": 1,
        "exporter_sha256": digest(Path(__file__)),
        "top": top,
        "clock": clock,
        "rtl_params": list(params),
        "rtl_defines": list(defines),
        "evaluated_params": list(
            params if evaluated_params is None else evaluated_params
        ),
        "include_dirs": [
            os.path.relpath(Path(path).resolve(), root) for path in include_dirs
        ],
        "tools": versions,
        "input_kind": "firrtl" if firrtl else ("rtlil" if rtlil else "verilog"),
        "source_map": map_input,
        "sources": [str(path.relative_to(root)) for path in sources],
    }
    directory = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        return build(target, root, inputs, sources, yosys, uclean)
    finally:
        os.close(directory)


def build(target, root, inputs, sources, yosys, uclean):
    cached = cached_export(target, inputs, root)
    if cached is not None:
        return cached
    top, clock = inputs["top"], inputs["clock"]
    with tempfile.TemporaryDirectory(dir=target) as work:
        stage = Path(work)
        snapshot = "design.il" if yosys else "design.fir"
        source_map, model = "source-map.json", "model"
        clock_map = stage / source_map
        if inputs["input_kind"] != "verilog":
            dependencies = list(inputs["sources"])
            shutil.copyfile(sources[0], stage / snapshot)
            if inputs["source_map"]:
                dependencies.append(inputs["source_map"])
                shutil.copyfile(root / inputs["source_map"], stage / source_map)
            elif not yosys:
                lines = (stage / snapshot).read_text(encoding="utf-8").splitlines()
                locations = {
                    number: match[1]
                    for number, line in enumerate(lines, 1)
                    if (match := re.search(r"@\[(.*)\]\s*$", line))
                }
                write_json(
                    stage / source_map,
                    {
                        "schema_version": 1,
                        "source": snapshot,
                        "locations": locations,
                    },
                )
            if yosys and (not inputs["source_map"] or not clock):
                if inputs["source_map"]:
                    clock_map = stage / "clock-map.json"
                script = (
                    f"read_rtlil design.il; hierarchy -top {top}; proc -noopt; "
                    f"flatten -noscopeinfo; write_json {clock_map.name}"
                )
                subprocess.run([yosys, "-Qq", "-p", script], cwd=stage, check=True)
        else:
            dependencies = elaborate(
                yosys,
                top,
                sources,
                inputs["evaluated_params"],
                inputs["rtl_defines"],
                inputs["include_dirs"],
                root,
                stage,
            )
        key, build_inputs = fingerprint(inputs, root, dependencies)
        command = [
            uclean,
            "convert",
            "--expect-properties",
            "0",
            "--top",
            top,
            "--out",
            model,
        ]
        if yosys:
            command.extend(["--word-model", "--yosys", yosys])
        clock = clock or infer_clock(stage, top, yosys, clock_map)
        if clock:
            command.extend(["--clock", clock])
        subprocess.run([*command, snapshot], cwd=stage, check=True)
        model_manifest = stage / model / "manifest.json"
        metadata = json.loads(model_manifest.read_text())
        metadata["source_root"] = "."
        write_json(model_manifest, metadata)
        # Keep the old manifest and its immutable artifacts readable until
        # the new bundle and manifest have both been published.
        bundle = Path("uclean-artifacts") / stage.name
        manifest = {
            "schema_version": 1,
            "top": top,
            "clock": metadata["clock"],
            "build_fingerprint": key,
            "build": build_inputs,
            "model": str(bundle / model),
            "snapshot": {
                "path": str(bundle / snapshot),
                "sha256": digest(stage / snapshot),
            },
            "source_map": {
                "path": str(bundle / source_map),
                "sha256": digest(stage / source_map),
            },
        }
        artifacts = stage / "artifacts"
        artifacts.mkdir()
        for name in (snapshot, source_map, model):
            (stage / name).rename(artifacts / name)
        destination = target / bundle
        destination.parent.mkdir(exist_ok=True)
        artifacts.rename(destination)
        write_json(stage / "uclean-export.json", manifest)
        (stage / "uclean-export.json").replace(target / "uclean-export.json")
    return manifest


def export_picker_build(config_path, target):
    config = json.loads(config_path.read_text(encoding="utf-8"))
    ordered_sources = []
    include_dirs = []
    command_defines = {
        item.split("=", 1)[0].strip(): item.strip() for item in config["rtl_defines"]
    }
    defines = {}
    for line in config["filelist"].splitlines():
        lexer = shlex.shlex(line, posix=True)
        lexer.quotes = '"'
        lexer.commenters = ""
        lexer.whitespace_split = True
        tokens = iter(lexer)
        for token in tokens:
            if token.startswith("+incdir+"):
                include_dirs.extend(token[len("+incdir+") :].split("+"))
            elif token == "-I" or token.startswith("-I"):
                include_dirs.append(token[2:] or next(tokens))
            elif token.startswith(("-D", "+define+")):
                macros = (
                    token[len("+define+") :].split("+")
                    if token.startswith("+")
                    else [token[2:] or next(tokens)]
                )
                defines.update((macro.split("=", 1)[0], macro) for macro in macros)
            elif token == "-v":
                ordered_sources.append(next(tokens))
            elif token.startswith("-v") and Path(token[2:]).suffix in (".sv", ".v"):
                ordered_sources.append(token[2:])
            elif not token.startswith(("-", "+")) and Path(token).suffix.lower() in (
                ".v",
                ".sv",
            ):
                ordered_sources.append(token)
            elif token.startswith(("-", "+")):
                raise ValueError(f"Unsupported formal filelist option: {token}")
    defines.update(command_defines)
    sources = list(dict.fromkeys([*ordered_sources, *config["sources"]]))
    return export(
        config["top"],
        sources,
        target,
        picker_version=config["picker_version"],
        clock=config["clock"] or None,
        params=config["rtl_params"],
        evaluated_params=config["evaluated_params"] or None,
        defines=list(defines.values()),
        include_dirs=list(dict.fromkeys([*include_dirs, *config["include_dirs"]])),
    )


def snapshot_top(source):
    text = source.read_text(encoding="utf-8")
    if source.suffix.lower() == ".fir":
        match = re.search(r"^\s*circuit\s+(\w+)\s*:", text, re.MULTILINE)
    else:
        match = re.search(
            r"^attribute \\top 1\s*\n(?:attribute [^\n]+\n)*"
            r"module (?:[^\n]+  # )?\\(\w+)\s*$",
            text,
            re.MULTILINE,
        )
        if not match and len(re.findall(r"^module ", text, re.MULTILINE)) == 1:
            match = re.search(r"^module (?:[^\n]+  # )?\\(\w+)\s*$", text, re.MULTILINE)
    if not match:
        raise ValueError("Could not identify the snapshot top; specify --sname NAME")
    return match[1]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--top")
    parser.add_argument("--out", required=True)
    parser.add_argument("--target-name")
    parser.add_argument(
        "--package", action="store_true", help="Create a standalone Python DUT package"
    )
    parser.add_argument("--picker-version")
    parser.add_argument("--build-config", type=Path)
    parser.add_argument("--clock")
    parser.add_argument("--source-map", type=Path)
    parser.add_argument("--rtl-param", action="append", default=[])
    parser.add_argument("--rtl-define", action="append", default=[])
    parser.add_argument("sources", nargs="*", type=Path)
    args = parser.parse_args()
    try:
        if args.build_config:
            export_picker_build(args.build_config, Path(args.out))
            raise SystemExit(0)
        if not args.sources or not args.picker_version:
            parser.error("expected RTL inputs and --picker-version, or --build-config")
        top = args.top or snapshot_top(args.sources[0])
        target = Path(args.out)
        if args.package:
            name = args.target_name or top
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError("Expected a simple DUT package name")
            if not args.out or args.out.endswith("/"):
                target /= name
            target /= "UT_" + name
            initializer = target / "__init__.py"
            if (
                initializer.exists()
                and initializer.read_text() != "from . import uclean_package\n"
            ):
                raise ValueError(
                    f"Refusing to replace an existing DUT package at {target}"
                )
        export(
            top,
            args.sources,
            target,
            picker_version=args.picker_version,
            clock=args.clock,
            params=args.rtl_param,
            defines=args.rtl_define,
            source_map=args.source_map,
        )
        if args.package:
            shutil.copyfile(
                Path(__file__).resolve().parents[1] / "uclean_package.py",
                target / "uclean_package.py",
            )
            initializer.write_text("from . import uclean_package\n", encoding="utf-8")
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"picker --formal-backend uclean: {error}") from None
