# Contributing

Use synthetic entity IDs and snapshots in issues, tests, examples, and pull requests. Do not commit HA tokens, exported live states, personal mappings, or generated local packages. Keep public-facing documentation and release notes generic: avoid private host or connector names, weather-station identifiers, household layout or device placement, occupancy schedules, local commissioning dates, and measured installation-specific calibration. Use illustrative values in examples and distinguish them from shipped defaults. Record actual installed policy, commissioning and acceptance evidence privately.

## Architecture

The canonical controller is `custom_components/house_climate/controller/`. It is standard-library Python and is also packaged as `house_climate` for the CLI. The root `house_climate/` module is a source-checkout import shim.

- `config.py`: versioned rooms, profiles, schedules, and validation.
- `sensors.py`: freshness, physical-source fusion, extremes, and trends.
- `policy.py`: pure decisions; no I/O.
- `executor.py`: acknowledged commands and all-off transitions.
- `ha_package.py`: independent HA lease/watchdog generation.
- `legacy*.py`: version-1 compatibility only.
- Native `config_flow.py`, `runtime.py`, and `sensor.py`: HA editor, worker bridge, and diagnostics.

Keep behavior dependent on configuration, never on display names or particular manufacturers.

The registered HA domain, storage keys, helper IDs, add-on slug, legacy configuration paths, and Python import package retain `house_climate` for upgrade compatibility. Use Home Climate in visible names and `home-climate` for new CLI commands. Keep the shared legacy process-lock path so mixed versions cannot control the same equipment concurrently.

## Checks

Core (Python 3.11+):

```sh
python -m pip install -e '.[test]'
python -m unittest discover -s tests -v
home-climate --config config.example.toml check-config
home-climate --config config.example.toml demo
```

Native integration (Python 3.14):

```sh
python -m pip install -e '.[test]' -r requirements/homeassistant/requirements.txt 'prometheus-client==0.21.0'
python tests_homeassistant/install_bluetooth_requirements.py
python tests_homeassistant/install_homekit_requirements.py
python -m unittest discover -s tests_homeassistant -v
python scripts/package_hacs.py
```

Tests cover arbitration, shared heads, sensor failures, schedules/DST, room edits, migration, shadow isolation, shutdown, unit conversion, and rendered watchdog templates. Native tests use a real HA state/service registry. No tests connect to physical equipment.

The HomeKit contract test uses HA's own Thermostat bridge class, without running a bridge or pairing a device. This is not a substitute for the Apple Home and Siri pilot.

## Packaging

Keep versions aligned in `pyproject.toml`, the integration manifest, and add-on metadata. Update the changelog when behavior or migration requirements change.

The Build and release workflow runs tests before building native installation artifacts, source-build add-on bundles, and AMD64/ARM64 GHCR images. Pull requests do not publish images or releases. GHCR version and latest tags may be refreshed; commit tags/digests identify exact container builds.

On the default branch, successful checks publish a GitHub Release named `v<manifest version>` at the checked commit, with changelog notes and the four installation/source bundles. Marketplace reads these releases for versioned updates. To ship a new version, bump all three version files and add the matching `## <version>` changelog entry before merging. No manual tag push or extra token is needed.

Published releases and their tags/assets are left unchanged on subsequent runs of the same version. Uploads are staged in a draft; rerun the original workflow if an upload fails. A draft can resume only at its original tag's commit. Release publishing has write permission only in the final default-branch job.

Release-publisher tests use Node.js 20+ and mocked GitHub APIs (`node --test tests_release/*.test.cjs`). Archive validation runs these tests alongside the Python suites from the packaged source.

`scripts/package_hacs.py` creates a manual integration ZIP and a public-repository candidate from an explicit file allowlist. The candidate has generic examples, tests, and its own CI. It contains no Git history. Review it before publication; producing the artifact does not publish it.

The full Home Assistant suite includes Bluetooth freshness and room purifier
control tests. The Bluetooth tests use dependencies pinned by HA's manifests
and exercise the real remote scanner with synthetic packets and no Bluetooth
hardware. After setting up the native test environment above, you can run
just these two modules locally.

```sh
python -m unittest tests_homeassistant.test_bluetooth_freshness tests_homeassistant.test_purifier_controls -v
```

Registry fixtures initialize config entries before loading the entity and device
registries to match Home Assistant startup.

## Home Assistant Core updates

The native suite, archive validation and isolated Dyson tests share
[one Core pin](requirements/homeassistant/requirements.txt). Run
`bash scripts/check_homeassistant.sh` in a fresh Python 3.14 environment with
Node.js 20+ to reproduce the native and distribution checks.

[Home Assistant Core updates](.github/workflows/home-assistant.yml) checks the
latest stable GitHub release daily at 09:37 UTC. To retry, select that workflow
under Actions and choose **Run workflow** on the default branch. Existing
proposals, including closed ones, suppress repeats for that version.

For a newer release, a read-only job checks the exact PyPI wheel, runs the
same native and distribution checks, then tests the reviewed Dyson provider
with stock and patched callbacks. Failures leave the current pin in place.
Check the failed step in Actions for details.

After success, a separate job checks that the release and default branch are
still current. It opens a PR with the pin and a [release record](docs/home-assistant-releases/),
requests the repository owner's review and assigns the PR to them. Each record
links the official release notes, highlights up to six changes relevant to
Home Climate where available, and links the passing run. Review the full
changelog for changes outside that selection.

The repository must allow GitHub Actions to create pull requests under
**Settings → Actions → General → Workflow permissions**. If creation is
blocked, the job logs a comparison link for the tested branch. The workflow
never approves or merges a PR, changes the Marketplace minimum version, or
updates a running Home Assistant instance.
