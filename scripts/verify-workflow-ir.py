"""Check Suite's Workflow IR and Runner against their pinned Conductor sources."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
IGNORED = {"target", ".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".runner", "build", "dist"}


def release_at(path, *, runner):
    pin = json.loads(path.read_text(encoding="utf-8"))
    release = pin["release"]
    if (pin["schema"] != "aixand-ir/artifact-1" or release["schema"] != "aixand-ir/source-release-1"
            or release["runner"] is not runner):
        raise ValueError("Unexpected Conductor source artifact type: " + path.name)
    return release


def verify_tree(snapshot, expected, component):
    if not {"Cargo.toml", "Cargo.lock"} <= expected.keys():
        raise ValueError(f"{component} source pin is missing Cargo inputs")
    if snapshot.is_symlink():
        raise ValueError(f"{component} snapshot must be a local source directory")

    def ignored(name):
        return name in IGNORED or name.endswith((".pyc", ".egg-info")) or name == ".env" or name.startswith(".env.")

    observed = set()
    for directory, children, files in os.walk(snapshot):
        children[:] = sorted(name for name in children if not ignored(name))
        directory = Path(directory)
        for name in children + sorted(name for name in files if not ignored(name)):
            path = directory / name
            relative = path.relative_to(snapshot).as_posix()
            if path.is_symlink():
                raise ValueError(f"{component} snapshot contains a symlink: {relative}")
            if name in children or (relative == ".gitignore" and relative not in expected):
                continue
            if relative not in expected:
                raise ValueError(f"Unexpected {component} source file: {relative}")
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected[relative]:
                raise ValueError(f"{component} source checksum mismatch: {relative}")
            observed.add(relative)
    if missing := expected.keys() - observed:
        raise ValueError(f"Missing {component} source files: " + ", ".join(sorted(missing)))


def verify(root, *, runner=False):
    ir = release_at(root / "release/workflow-ir.lock.json", runner=False)
    verify_tree(root / "workflow/ir", ir["files"], "Workflow IR")
    if not runner:
        return ir["version"]

    bundle = release_at(root / "release/workflow-runner.lock.json", runner=True)
    files = bundle["files"]
    if {name.removeprefix("ir/"): checksum for name, checksum in files.items() if name.startswith("ir/")} != ir["files"]:
        raise ValueError("Runner's combined artifact pins a different Workflow IR snapshot")
    sources = {name.removeprefix("runner/"): checksum for name, checksum in files.items() if name.startswith("runner/")}
    verify_tree(root / "workflow/runner", sources, "Runner")
    return next(item["version"] for item in bundle["packages"] if item["name"] == "aixand-job-runner")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner", action="store_true", help="Also verify the Runner snapshot and its IR pin")
    args = parser.parse_args()
    try:
        version = verify(ROOT, runner=args.runner)
    except (KeyError, TypeError, ValueError, OSError, StopIteration) as error:
        guide = "RUNNER_SOURCE.md" if args.runner else "IR_SOURCE.md"
        sys.exit(f"{error}\nSee workflow/{guide} for the snapshot update procedure.")
    component = "Runner" if args.runner else "Workflow IR"
    print(f"Verified {component} {version} against the pinned Conductor source artifact")
