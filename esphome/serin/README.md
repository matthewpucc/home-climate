# Serin ESPHome lab profile

This is a greenfield configuration for **one NanoC6 receiver**. It carries
forward the board definition, Thread transport, encrypted API and CN105
serial format. The example has no HVAC controller, TX pin, remote temperature
feed, emergency thermostat, OTA service or HA write action. It cannot replace
an installed controller. Keep existing equipment and its writer unchanged.

| Package | Scope |
| --- | --- |
| [NanoC6](packages/nanoc6.yaml) | ESP32-C6, 4 MB flash, ESP-IDF 6.1.1, serial logging disabled |
| [Thread](packages/thread.yaml) | IPv6, OpenThread minimal end device, per-node API key, no API-disconnect reboot |
| [CN105 RX](packages/cn105-rx.yaml) | GPIO2, 2400 baud, 8E1, RX byte counts only |

Another endpoint must generate traffic on an isolated bench. A quiet bus
provides no evidence of power, activity, standby or safety. The logger reports
batch sizes only. No frame contents are recorded. No code interprets a
received byte as permission to operate.

## Check the configuration

From the repository root in a disposable Python 3.12 environment, run

```sh
python -m pip install esphome==2026.12.2
python esphome/serin/tests/validate.py
```

The check copies only the example and three packages to a temporary directory,
generates synthetic secrets, resolves the ESPHome configuration and checks
the expected interfaces. It runs without a device or a Thread network.
This check covers configuration only. Board fit, runtime behavior, electrical
isolation and the rollback path still need separate verification.

[example.yaml](example.yaml) describes one synthetic identity. For private
lab profiles, keep entry points and `secrets.yaml` under the ignored `local/`
directory and use `!include ../packages/…` there. Give each receiver its own
name and API key. Keep isolated Thread datasets, identity mappings, captures,
generated files and credentials out of Git. [secrets.yaml.example](secrets.yaml.example)
lists the two required keys. The same profile can represent any number of
independent receivers. No room mapping or voter membership is implied.

## Review driver changes

The [Serin workflow](../../.github/workflows/serin.yml) validates the example
on relevant pull requests. Scheduled and manual runs also compare the
[reference revision](tests/cn105-reference.txt) with upstream HEAD. Run
`bash esphome/serin/tests/review-driver.sh` for the same read-only report.
It needs network access. The comparison never executes the upstream code.
The reference tracks review history only. The receiver imports no CN105 driver.

A green check means the comparison ran successfully. Before adopting a
candidate, review the diff and test malformed or delayed replies, stale
power and activity evidence, remote temperature expiry, bus ownership during
API loss and reconnect, and per-image memory limits. Record evidence and a
human decision before updating the reference. The workflow cannot merge,
publish firmware or change equipment.
