#!/usr/bin/env bash
set -euo pipefail
target=$1
role=$2
candidates=$3
previous=$4
products=$5
evidence=$6
suite=$(cd "$(dirname "$0")/../.." && pwd -P)
python=${QUAL_PYTHON:-python3}
mkdir -p "$evidence"
evidence=$(cd "$evidence" && pwd -P)
candidates=$(cd "$candidates" && pwd -P)
previous=$(cd "$previous" && pwd -P)
products=$(cd "$products" && pwd -P)
retention_only=${AIXAND_TEST_RETENTION_ONLY:-0}
if [ "$retention_only" != 1 ]; then
    "$python" -B "$suite/scripts/qualification/alpha7-native.py" "$candidates" "$evidence/native" "$target" --role "$role"
fi
if [ "$role" = client ]; then exit; fi
receipt=$(find "$candidates" -type f -name installers.json)
metadata() { "$python" -c 'import json,sys; row=next(p for p in json.load(open(sys.argv[1]))["editions"] if p["role"]==sys.argv[2]); from functools import reduce; from operator import getitem; print(reduce(getitem, sys.argv[3:], row))' "$receipt" "$role" "$@"; }
earlier() { "$python" -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]][sys.argv[3]][sys.argv[4]])' "$suite/scripts/qualification/alpha6-inputs.json" "$target" "$1" "$2"; }
check() { printf '%s  %s\n' "$2" "$1" | shasum -a 256 -c; }
choose() { "$python" -c 'import json,sys; row=next(p for p in json.load(open(sys.argv[1]))["editions"] if p["role"]==sys.argv[2]); name,=[x for x in row["installers"] if x.endswith(sys.argv[3])]; print(name)' "$receipt" "$role" "$1"; }
find_asset() { find "$candidates" -type f -name "$1"; }
fixture=$(mktemp -d /tmp/cm6-XXXXXXXX)
fixture=$(cd "$fixture" && pwd -P)
build=$(metadata build)
if [ "$retention_only" = 1 ]; then
    node=/opt/node/bin/node
    retention_report=retention-cached.json
else
    bundle=$(metadata archive)
    archive=$(find_asset "$bundle")
    check "$archive" "$(metadata archive_sha256)"
    tar -xzf "$archive" -C "$fixture"
    touch "$fixture/OWNED_BY_CONVERSATION_QUALIFICATION"
    node="$fixture/runtime/node/bin/node"
    "$node" "$suite/scripts/qualification/qualify-manager.mjs" "$products" "$fixture/runtime" "$fixture" "$build" --preview 0.1.0-alpha.7
    cp "$fixture/qualification.json" "$evidence/manager.json"
    retention_report=retention.json
fi
old="$previous/$(earlier "$role" filename)"
check "$old" "$(earlier "$role" sha256)"
runner="$previous/$(earlier runner filename)"
check "$runner" "$(earlier runner sha256)"
tar -xzf "$runner" -C "$fixture"
if [ "$role" = server ]; then
    package=$(choose '-setup')
    if [ ! -x "$old" ]; then chmod +x "$old"; fi
elif [ "$target" = macos-arm64 ]; then
    package=$(choose '.app.tar.gz')
    dmg=$(choose '.dmg')
    check "$(find_asset "$dmg")" "$(metadata installer_sha256 "$dmg")"
    "$python" -B "$suite/scripts/qualification/alpha7-macos-bundle.py" "$(find_asset "$dmg")" "$(find_asset "$package")" "$build" "$evidence/bundle.json"
else
    package=$(choose '.deb')
fi
incoming=$(find_asset "$package")
sha=$(metadata installer_sha256 "$package")
check "$incoming" "$sha"
export TMPDIR=/tmp
"$node" "$suite/scripts/qualification/alpha7-retention.mjs" "$old" "$(earlier "$role" sha256)" "$incoming" "$sha" "$build" "$fixture/handoff/artifacts" "$fixture/upgrade" "$evidence/$retention_report" "$role"
