#!/usr/bin/env bash
# Run from the repository root, with the dyson-check image already built.
set -euo pipefail
tag=${1:?expected release tag}
sha=${2:?expected commit SHA}
[[ "$tag" =~ ^v?[0-9]+\.[0-9]+\.[0-9]+(-(alpha|beta|rc)\.[0-9]+)?$ ]]
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
git init --quiet --bare "$work/upstream"
git -C "$work/upstream" fetch --quiet --depth=1 --no-tags \
    https://github.com/cmgrayb/hass-dyson.git "refs/tags/$tag"
[[ $(git -C "$work/upstream" rev-parse 'FETCH_HEAD^{commit}') == "$sha" ]] || {
    echo "Release tag no longer points to the expected commit" >&2
    exit 1
}

# Read explicit blobs only. Never run upstream setup code or check out symlinks.
provider=custom_components/hass_dyson
mkdir -p "$work/source/$provider" "$work/review"
for name in device.py device_utils.py const.py manifest.json; do
    git -C "$work/upstream" show "$sha:$provider/$name" | sed 's/\r$//' > "$work/source/$provider/$name"
done
python3 - "$work/source/$provider/manifest.json" "${tag#v}" <<'PY'
import json, sys
from pathlib import Path
manifest = json.loads(Path(sys.argv[1]).read_text())
if manifest["domain"] != "hass_dyson" or manifest["version"] != sys.argv[2]:
    raise SystemExit("Unexpected provider domain or release version")
PY

cp -R --parents custom_components/house_climate tests_homeassistant/test_dyson_shadow.py \
    docs/provider/check_observer.py docs/provider/check_heater_frames.py "$work/review/"
chmod -R a+rX "$work/source" "$work/review"

check() {
    docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
        --user 65534:65534 --tmpfs /tmp:rw,nosuid,nodev,size=128m \
        --mount "type=bind,src=$work/review,dst=/review,readonly" \
        --mount "type=bind,src=$work/source,dst=/provider,readonly" \
        -e "EXPECT_FRAME_HOOK=$1" dyson-check python -m unittest -v "${@:2}"
}
observer=docs.provider.check_observer.ProviderObserverTest.test_provider_callback
echo "Checking stock $tag at $sha"
check no "$observer"
echo "Applying the proposed frame hook in the disposable source directory"
git -C "$work/source" apply "$PWD/docs/provider/hass-dyson-0.40.1.patch"
chmod a+r "$work/source/$provider/device.py"
check yes "$observer" docs.provider.check_heater_frames
