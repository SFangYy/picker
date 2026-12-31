"""Metadata for the exported uClean DUT. Importing it needs only Python."""

import json
from pathlib import Path


_root = Path(__file__).resolve().parent
metadata = json.loads((_root / "uclean-export.json").read_text(encoding="utf-8"))
build_fingerprint = metadata["build_fingerprint"]
model_path = _root / metadata["model"]
snapshot_path = _root / metadata["snapshot"]["path"]
source_map_path = _root / metadata["source_map"]["path"]


def require_uclean():
    """Load the optional Python bindings when a caller needs them."""
    try:
        import uclean
    except ModuleNotFoundError as error:
        if error.name != "uclean":
            raise
        raise ImportError(
            "Install the uClean Python package to use its verification API"
        ) from error
    return uclean
