"""Build or collect qualified product handoffs into an offline Suite release kit."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/runtime"))
import dependencies

PRODUCTS = ("undercurrent", "runner", "carrier", *dependencies.MANAGERS, "orchestration-mcp")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stage_product(name, handoff, kit):
    from catalog import host, check_baseline
    from releases import validate, MANIFEST

    descriptor = json.loads((handoff / "product-descriptor.json").read_text())
    proof = json.loads((handoff / "verification-report.json").read_text())
    artifact, manifest = validate(handoff / "artifacts", expected=descriptor["manifest_sha256"])
    if manifest["target"] != host():
        raise ValueError("A Suite kit must use qualified releases for the native target")
    check_baseline(manifest["baseline"])
    manifest_hash = digest(artifact / MANIFEST)
    if not proof.get("verified") or not proof.get("installation_tested") or proof["manifest_sha256"] != manifest_hash:
        raise ValueError("Missing matching installed-product verification: " + name)
    product_id = ("aixand-suite/orchestration-mcp" if name == "orchestration-mcp"
                  else "manager-suite/" + name if name in dependencies.MANAGERS else name)
    if set(manifest["products"]) != {product_id}:
        raise ValueError("Unexpected product selection: " + name)
    product = manifest["products"][product_id]
    if name == "undercurrent" and ["{command:uc}", "settings", "--help"] not in product["verification"]:
        raise ValueError("Undercurrent release lacks the verified settings command. Rebuild and qualify its product handoff before packaging Suite.")
    if name == "conductor" and (set(product["commands"]) != {"conductor"} or
                                "runtime/packages/orchestration/conversation/dist/cli.js" not in product["files"]):
        raise ValueError("Conductor release lacks its Suite runtime entry point")
    shutil.copytree(artifact, kit / "artifacts" / name)
    shutil.copyfile(handoff / "verification-report.json", kit / f"{name}-verification.json")
    licenses = []
    if acceptance := product.get("license_acceptance"):
        file = product["files"][acceptance["path"]]
        text = (artifact / file["artifact"]).read_text(encoding="utf-8")
        licenses.append({"product": product_id, "sha256": acceptance["sha256"], "text": text})
    return {"id": name, "artifact": f"artifacts/{name}", "baseline": manifest["baseline"],
            "manifest_sha256": manifest_hash, "products": {product_id: {
                "release": product["release"], "version": product["version"], "commands": sorted(product["commands"])}},
            "licenses": licenses}


def collect(handoffs, output, helper):
    sys.path.insert(0, str(helper))
    from catalog import host

    if output.exists():
        raise ValueError("Choose a fresh product kit directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".products-", dir=output.parent) as temporary:
        stage = Path(temporary) / "kit"
        stage.mkdir()
        shutil.copytree(helper, stage / "consumer", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        names = (*PRODUCTS, "conductor") if "conductor" in handoffs else PRODUCTS
        catalog = {
            "schema": 1, "target": host(),
            "assemblies": [stage_product(name, handoffs[name].resolve(), stage) for name in names],
            "consumer": {p.relative_to(stage).as_posix(): digest(p)
                for p in sorted((stage / "consumer").rglob("*")) if p.is_file()},
        }
        (stage / "catalog.json").write_text(json.dumps(catalog, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        stage.rename(output)
    return output


def add_conductor(kit, handoff, output, helper):
    """Extend an existing reviewed native kit without modifying its files."""
    sys.path.insert(0, str(helper))
    from catalog import host

    if output.exists() or output.is_relative_to(kit):
        raise ValueError("Choose a fresh output outside the base product kit")
    catalog = json.loads((kit / "catalog.json").read_text())
    ids = [row["id"] for row in catalog["assemblies"]]
    if catalog["schema"] != 1 or catalog["target"] != host() or sorted(ids) != sorted(PRODUCTS):
        raise ValueError("Expected an unchanged base kit for this native target")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".conductor-kit-", dir=output.parent) as temporary:
        stage = Path(temporary) / "kit"
        shutil.copytree(kit, stage)
        catalog["assemblies"].append(stage_product("conductor", handoff, stage))
        (stage / "catalog.json").write_text(json.dumps(catalog, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        stage.rename(output)
    return output


def build(source, work, *, pinned_conductor=True):
    """External handoffs retain their public release identities; Suite builds its tools."""
    sys.path.insert(0, str(source / "aixand-suite/scripts/dev"))
    from catalog import host
    work.mkdir(parents=True, exist_ok=False)
    handoffs = dependencies.handoffs(work / "published", host())
    if pinned_conductor and (conductor := dependencies.conductor_handoff(work / "published", host())):
        handoffs["conductor"] = conductor
    for name in ("runner", "orchestration-mcp"):
        suite = source / "aixand-suite"
        project = suite / "workflow/runner" if name == "runner" else suite
        metadata = tomllib.loads((project / 'installation.toml').read_text())
        product_id = 'runner' if name == 'runner' else 'aixand-suite/orchestration-mcp'
        product = metadata['products'][product_id]
        version = product.get('version') or tomllib.loads((project / 'Cargo.toml').read_text())['package']['version']
        canonical = dependencies.suite_handoff(name, version, suite, work / 'published', host())
        if canonical is not None and not canonical_compatible(canonical):
            print('Build-only: published ' + name + ' requires a newer host; building an unpublished host-qualified candidate.', flush=True)
            canonical = None
        if canonical is not None:
            handoffs[name] = canonical
            print('Reusing canonical published ' + name + ' ' + version, flush=True)
            continue
        artifact, report = work / name / "artifact", work / name / "verification.json"
        def run(*args):
            subprocess.run([sys.executable, "-B", str(suite / "scripts/dev/cli.py"),
                "--project", str(project), *map(str, args)], cwd=project, check=True)
        run("package", "--output", artifact)
        run("verify", "--artifact", artifact, "--install", "--report", report)
        handoff = work / name / "handoff"
        run("export-release", "--artifact", artifact, "--report", report, "--output", handoff)
        handoffs[name] = handoff
    return handoffs


def canonical_compatible(handoff):
    """Only explicit build-only jobs may build an older-host candidate instead."""
    from catalog import check_baseline
    from core import Failure
    manifest = json.loads((handoff / 'artifacts/release-manifest.json').read_text())
    try:
        check_baseline(manifest['baseline'])
    except Failure as error:
        if (os.environ.get('AIXAND_RELEASE_SEQUENCE') == '0'
                and str(error) == 'Host is older than the declared platform baseline'):
            return False
        raise
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT.parent)
    parser.add_argument("--build", action="store_true", help="Download pinned external releases and build Suite-owned Runner and MCP")
    parser.add_argument("--work", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--conductor", type=Path, help="Qualified Conductor product handoff")
    parser.add_argument("--base-kit", type=Path, help="Extend an existing product kit with Conductor")
    for name in PRODUCTS:
        parser.add_argument("--" + name, type=Path)
    args = parser.parse_args()
    source = args.source.resolve()
    helper = source / "aixand-suite/scripts/dev"
    if args.base_kit:
        if args.build or not args.conductor or any(getattr(args, name.replace("-", "_")) for name in PRODUCTS):
            parser.error("--base-kit accepts only a Conductor handoff")
        print(add_conductor(args.base_kit.resolve(), args.conductor.resolve(), args.output.resolve(), helper))
        return
    if args.build:
        if not args.work:
            parser.error("--build requires a fresh --work directory")
        handoffs = build(source, args.work.resolve(), pinned_conductor=not args.conductor)
    else:
        defaults = {
            name: source / "aixand-suite/dist/handoffs" / name for name in PRODUCTS
        }
        defaults["runner"] = source / "aixand-suite/workflow/runner/dist/installers/handoff/runner"
        handoffs = {name: getattr(args, name.replace("-", "_")) or defaults[name] for name in PRODUCTS}
    if args.conductor:
        handoffs["conductor"] = args.conductor
    print(collect(handoffs, args.output.resolve(), helper))


if __name__ == "__main__":
    main()
