"""Record component identities for a newly assembled private application runtime."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from artifacts import canonical, digest_file
from components import inventory, require
from connect_payload import INSTALLERS, MANAGED, stage_managed


def record(root, runtime, role, target, *, managed_connect=None, exact_connect_version=True):
    root, runtime = Path(root), Path(runtime)
    versions = inventory(root)
    if managed_connect:
        version = versions['connect']['version'] if exact_connect_version else None
        stage_managed(managed_connect, runtime / 'connect', version,
                      require_installers=exact_connect_version)
    scopes = {
        "server": [("server", "server"), ("python", "python"),
                   ("bin/aixand-terminal-bridge" + (".exe" if target.startswith("windows-") else ""), "bin/aixand-terminal-bridge" + (".exe" if target.startswith("windows-") else "")),
                   ("bin/aixand-workflow-bridge" + (".exe" if target.startswith("windows-") else ""), "bin/aixand-workflow-bridge" + (".exe" if target.startswith("windows-") else ""))],
        "web": [("web", "")], "vox": [("voice/python", "python")], "connect": [("connect/companion.pyz", "companion.pyz")],
    }
    scopes["connect"].extend(("connect/" + name, name) for name in (*MANAGED, INSTALLERS)
                             if (runtime / "connect" / name).is_file())
    components = {}
    for component, paths in scopes.items():
        if component == "web" and role == "server":
            continue
        if not all((runtime / source).exists() for source, _ in paths):
            continue
        files = {}
        for source, destination in paths:
            path = runtime / source
            for file in sorted(path.rglob("*")) if path.is_dir() else [path]:
                if not file.is_file():
                    continue
                require(file.resolve().is_relative_to(runtime.resolve()), "Runtime component link escapes its root")
                name = (Path(destination) / file.relative_to(path)).as_posix() if path.is_dir() else destination
                files[name] = {"sha256": digest_file(file), "size": file.stat().st_size,
                               "executable": bool(file.stat().st_mode & 0o111)}
        require(files, "Empty runtime component")
        item = versions[component]
        body = {"schema": 1, "component": component, "version": item["version"], "target": target,
                "kind": item["kind"], "activation": item["activation"], "requires": {}, "inputs": {}, "files": files}
        components[component] = {key: body[key] for key in ("version", "target", "kind", "activation", "requires", "inputs")}
        components[component]["release"] = hashlib.sha256(canonical(body)).hexdigest()
    require("server" in components or role == "client", "Application runtime has no complete Server component")
    from components import load_catalog
    baseline = {"schema": 1, "version": load_catalog(root)["suite"]["version"], "role": role, "target": target, "components": components}
    (runtime / "components.json").write_text(json.dumps(baseline, indent=2) + "\n")
    return baseline


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('runtime', type=Path)
    parser.add_argument('role')
    parser.add_argument('target')
    parser.add_argument('--managed-connect-archives', type=Path,
                        help='Use reviewed companion archives that may have different versions')
    args = parser.parse_args()
    managed = args.managed_connect_archives or os.environ.get('AIXAND_MANAGED_CONNECT_BUNDLES')
    result = record(args.source, args.runtime, args.role, args.target,
                    managed_connect=managed, exact_connect_version=args.managed_connect_archives is None)
    print(json.dumps(result, indent=2))
