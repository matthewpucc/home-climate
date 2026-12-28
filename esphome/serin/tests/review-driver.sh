#!/usr/bin/env bash
# Compare data in a temporary bare repository. Never check out the candidate.
set -euo pipefail
ref=$(cat "$(dirname "$0")/cn105-reference.txt")
[[ $ref =~ ^[0-9a-f]{40}$ ]] || exit 1
upstream=https://github.com/MitsubishiCN105ESPHome/MitsubishiCN105ESPHome
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
git clone --quiet --bare --single-branch "$upstream.git" "$work/driver.git"
cd "$work/driver.git"
head=$(git rev-parse HEAD)
echo "### [Compare CN105 revisions]($upstream/compare/$ref...$head)"
if ! git merge-base --is-ancestor "$ref" "$head"; then
  echo "History diverged or the reference is missing. Reconcile before review."
  exit 1
fi
echo "$(git rev-list --count "$ref..$head") commits since the review reference."
if git diff --quiet "$ref" "$head" -- components/cn105; then
  echo "No change to the driver component."
else
  git diff --shortstat "$ref" "$head" -- components/cn105
  echo
  echo "Human review required before adopting any driver change."
  echo
  changed=$(git diff --name-only "$ref" "$head" -- components/cn105)
  if grep -Eq '/(bus_gate|pac_|ha_availability|connect_handshake)' <<< "$changed"; then
    echo "- Bus handoff changed. Verify ownership during HA loss and recovery."
  fi
  if grep -Eq '/(climateControls|hp_writings|heatpump_profile)' <<< "$changed"; then
    echo "- Command or profile handling changed. Recheck remote expiry and stop evidence."
  fi
  if grep -Eq '/(cycle_management|request_scheduler|info_request|frame_parser)' <<< "$changed"; then
    echo "- Timing or parsing changed. Replay delayed, malformed and missing replies."
  fi
  echo
  echo "Check observation semantics, bus ownership, remote temperature fallback,"
  echo "timeouts, reconnect behavior and the C6 build budget."
  echo "::notice::CN105 component changes await review" >&2
fi
