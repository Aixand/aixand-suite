#!/usr/bin/env bash
set -euo pipefail
role=$1
input=scripts/qualification/undercurrent-suite-inputs.json
mkdir -p build/proof
candidate_name=$(jq -er .undercurrent.archive "$input")
candidate=$(find "$PWD/build/undercurrent" -type f -name "$candidate_name")
candidate_sha=$(jq -er .undercurrent.archiveSha256 "$input")
printf '%s  %s\n' "$candidate_sha" "$candidate" | shasum -a 256 -c
entry=$(tar -tzf "$candidate" | awk '/\/artifacts\/release-manifest\.json$/')
tar -xOf "$candidate" "$entry" > build/manifest.json
printf '%s  %s\n' "$(jq -er .undercurrent.manifestSha256 "$input")" build/manifest.json | shasum -a 256 -c
asset=$(jq -er --arg role "$role" '.suite[$role].asset' "$input")
work=$(mktemp -d /tmp/uc-XXXXXXXX)
work=$(cd "$work" && pwd -P)
package="$work/$asset"
curl -fLsS --retry 3 --max-time 600 -o "$package" "https://github.com/Aixand/aixand-suite/releases/download/suite/v0.1.0-alpha.7/$asset"
printf '%s  %s\n' "$(jq -er --arg role "$role" '.suite[$role].sha256' "$input")" "$package" | shasum -a 256 -c
if [[ "$role" == server ]]; then
    chmod +x "$package"
    mkdir "$work/installer-home"
    HOME="$work/installer-home" XDG_CONFIG_HOME="$work/installer-home/config" "$package" install --directory "$work/app" --configure-later --installation-mode isolated --yes
    runtime="$work/app/runtime"
else
    tar -xzf "$package" -C "$work"
    runtime="$work/Aixand.app/Contents/Resources/runtime"
fi
test "$(jq -er .build "$runtime/manifest.json")" = "$(jq -er --arg role "$role" '.suite[$role].build' "$input")"
test "$(jq -er .version "$runtime/manifest.json")" = 0.1.0-alpha.7
"$runtime/node/bin/node" suite-fixture/scripts/runtime/qualify-undercurrent.mjs --product undercurrent --native-feed "$2" \
  --runtime "$runtime" --old-artifact "$runtime/products/artifacts/undercurrent" \
  --new-archive "$candidate" --new-sha256 "$candidate_sha" --new-manifest "$PWD/build/manifest.json" \
  --work "$work/case" --report "$PWD/build/proof/qualification.json" 2>&1 | tee build/proof/qualification.log
if [[ "$role" == server ]]; then
    python="$runtime/python/bin/python3"
    "$python" -I -B "$runtime/product-update-artifact.py" \
      --archive "$candidate" --output "$work/candidate" --helper "$runtime/products/consumer" \
      --archive-sha256 "$candidate_sha" --manifest-sha256 "$(jq -er .undercurrent.manifestSha256 "$input")" \
      --target macos-arm64 --selection undercurrent > build/proof/shared-candidate-manifest.json
    "$python" -I -B suite-fixture/scripts/qualification/qualify-undercurrent-maintenance.py \
      --previous "$runtime/products/artifacts/undercurrent" --candidate "$work/candidate" \
      --consumer "$runtime/products/consumer/consumer.py" --embedded-python "$python" \
      --report "$PWD/build/proof/shared-maintenance.json" 2>&1 | tee build/proof/shared-maintenance.log
fi
