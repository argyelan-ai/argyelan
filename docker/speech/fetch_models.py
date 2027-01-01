#!/usr/bin/env python3
"""Fetch the models of models.json into a folder, each checked against its
size and checksum. For CI and for trying the service by hand.

Usage: fetch_models.py <folder>      (standard library only)
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def main(root: Path) -> None:
    for entry in json.loads((Path(__file__).parent / "models.json").read_text())["files"]:
        target = root / entry["target"]
        if target.is_file() and digest(target) == entry["sha256"]:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        with urllib.request.urlopen(entry["url"], timeout=60) as source, part.open("wb") as out:
            while block := source.read(1 << 20):
                out.write(block)
        if part.stat().st_size != entry["size"] or digest(part) != entry["sha256"]:
            part.unlink()
            sys.exit(f"{entry['target']}: wrong checksum")
        part.chmod(0o644)  # the service runs as another user
        os.replace(part, target)
        print("fetched", entry["target"])
    for directory in [root, *(p for p in root.rglob("*") if p.is_dir())]:
        directory.chmod(0o755)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
