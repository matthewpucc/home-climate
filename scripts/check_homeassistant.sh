#!/usr/bin/env bash
# Shared by normal builds and proposed Home Assistant updates.
set -euo pipefail
python -m pip install '.[test]' -r requirements/homeassistant/requirements.txt 'prometheus-client==0.21.0'
python tests_homeassistant/install_bluetooth_requirements.py
python tests_homeassistant/install_homekit_requirements.py
python -m pip check
python - <<'PY'
from importlib.metadata import version
from pathlib import Path
pin = Path("requirements/homeassistant/requirements.txt").read_text().strip()
installed = "homeassistant==" + version("homeassistant")
if installed != pin:
    raise SystemExit(f"Expected {pin}, installed {installed}")
print("Testing", installed)
PY
python -m unittest discover -s tests_homeassistant -v
node --test tests_release/*.test.cjs
python scripts/package_hacs.py
python scripts/validate_distribution.py
