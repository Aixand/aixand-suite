#!/usr/bin/env bash
set -euo pipefail
role=$1
input=scripts/qualification/carrier-alpha7-inputs.json
mkdir -p build/proof
candidate_name=$(jq -er .carrier.archive "$input")
candidate=$(find "$PWD/build/carrier" -type f -name "$candidate_name")
candidate_sha=$(jq -er .carrier.archiveSha256 "$input")
printf '%s  %s\n' "$candidate_sha" "$candidate" | shasum -a 256 -c
entry=$(tar -tzf "$candidate" | awk '/\/artifacts\/release-manifest\.json$/')
tar -xOf "$candidate" "$entry" > build/manifest.json
printf '%s  %s\n' "$(jq -er .carrier.manifestSha256 "$input")" build/manifest.json | shasum -a 256 -c
suite_name=$(jq -er --arg role "$role" '.suite[$role].archive' "$input")
suite_archive=$(find "$PWD/build/suite" -type f -name "$suite_name")
printf '%s  %s\n' "$(jq -er --arg role "$role" '.suite[$role].archiveSha256' "$input")" "$suite_archive" | shasum -a 256 -c
work=$(mktemp -d /tmp/carr-XXXXXXXX)
tar -xzf "$suite_archive" -C "$work"
runtime="$work/runtime"
test "$(jq -er .build "$runtime/manifest.json")" = "$(jq -er --arg role "$role" '.suite[$role].build' "$input")"
test "$(jq -er .version "$runtime/manifest.json")" = 0.1.0-alpha.7
"$runtime/node/bin/node" scripts/runtime/qualify-carrier-alpha7.mjs --product carrier --local-native --local-catalog \
  --runtime "$runtime" --old-artifact "$runtime/products/artifacts/carrier" \
  --new-archive "$candidate" --new-sha256 "$candidate_sha" --new-manifest "$PWD/build/manifest.json" \
  --work "$work/case" --report "$PWD/build/proof/qualification.json" 2>&1 | tee build/proof/qualification.log
