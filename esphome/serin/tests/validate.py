"""Resolve only tracked lab inputs with temporary synthetic ESPHome secrets."""

import base64
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]


class ConfigLoader(yaml.SafeLoader):
    """Read ESPHome lambda bodies as inert text."""


ConfigLoader.add_constructor("!lambda", ConfigLoader.construct_scalar)


def resolve():
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "packages").mkdir()
        for name in ("example.yaml", "packages/nanoc6.yaml", "packages/thread.yaml",
                     "packages/cn105-rx.yaml"):
            shutil.copyfile(ROOT / name, work / name)
        # Synthetic TLVs for channel, PAN ID, extended PAN ID and network key.
        dataset = "000300000f010212340208" + secrets.token_hex(8) + "0510" + secrets.token_hex(16)
        key = base64.b64encode(secrets.token_bytes(32)).decode()
        values = {"example_api_key": key, "example_thread_dataset": dataset}
        assert values.keys() == yaml.safe_load((ROOT / "secrets.yaml.example").read_text()).keys()
        (work / "secrets.yaml").write_text(yaml.safe_dump(values))
        # Only synthetic data exists here. Keep the resolved YAML out of logs.
        result = subprocess.run(
            ["esphome", "config", "--show-secrets", "example.yaml"], cwd=work,
            stdout=subprocess.PIPE, text=True, check=True,
        )
        config = yaml.load(result.stdout, Loader=ConfigLoader)
        assert config["api"]["encryption"]["key"] == key
        assert config["openthread"]["tlv"] == dataset
        return config


def validate(config):
    assert config["esp32"]["variant"].upper() == "ESP32C6"
    assert config["esp32"]["framework"]["version"] == "6.1.1"
    assert config["esp32"]["flash_size"] == "4MB"
    assert config["network"]["enable_ipv6"]
    assert config["openthread"]["device_type"].upper() == "MTD"
    assert config["api"]["reboot_timeout"] == "0s"
    assert not config["api"].get("actions")
    assert config["logger"]["baud_rate"] == 0
    assert set(config) == {"substitutions", "esphome", "esp32", "logger", "network",
                           "openthread", "api", "uart"}
    for hook in ("on_boot", "on_loop", "on_shutdown", "includes"):
        assert not config["esphome"].get(hook)
    uart, = config["uart"]
    assert "tx_pin" not in uart
    assert uart["rx_pin"]["number"] == 2
    assert (uart["baud_rate"], uart["data_bits"], uart["parity"], uart["stop_bits"]) == (
        2400, 8, "EVEN", 1
    )
    assert uart["debug"]["direction"] == "RX"
    assert uart["debug"]["dummy_receiver"]


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run validation with Python assertions enabled")
    validate(resolve())
    print("Serin configuration checked with synthetic secrets and RX-only UART")
