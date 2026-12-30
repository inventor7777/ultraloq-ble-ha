# Contributing

## Issues

Use the [issue templates](https://github.com/inventor7777/ultraloq-ble-ha/issues/new/choose). For bugs, include:

- Exact lock model and firmware version, Home Assistant version, and integration version.
- Bluetooth path (built-in adapter, USB, or ESPHome proxy) and setup method (Xthings account or local).
- Steps to reproduce, expected behavior, and relevant debug logs covering the failure.

Review logs before sharing: they can identify locks by name and MAC address. Remove credentials and other private information. Action responses with **Redact PINs** unchecked contain real PINs; do not post them.

## Development and checks

Run from the repository root. Use Python 3.14 for the Home Assistant test dependencies; CI also tests the standalone scripts on Python 3.11.

```sh
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install -r tests/ha/requirements.txt
python -m pip install "ruff>=0.16,<0.17"

# Standalone tests: standard library only; remain compatible with Python 3.11.
for test in tests/test_*.py; do python "$test" || exit 1; done

# Home Assistant tests: Bluetooth is mocked.
python -m pytest -q tests/ha --timeout=30
```

The root `requirements.txt` is not needed for these tests. CI runs both suites, plus HACS and hassfest validation.

Run `ruff check path/to/changed.py` and `ruff format path/to/changed.py` on changed Python files. Ruff is not run by CI; avoid unrelated formatting changes and do not introduce new lint findings.

To test on hardware, copy `custom_components/ultraloq_ble/` into Home Assistant's `config/custom_components/` directory and restart Home Assistant.

## Code and regression tests

- `custom_components/ultraloq_ble/utecio/` contains the lock library and must remain independent of Home Assistant. The surrounding modules handle entities, setup, and actions.
- Protocol behavior is selected in `utecio/protocol.py`; model capabilities are defined by `known_devices` in `utecio/__init__.py`. Gate features using both protocol support and model capabilities, and preserve other models' behavior.
- Add a regression test for each bug fix. Put isolated parser/payload tests in `tests/test_*.py` (see `test_autolock_payload.py`), and session, entity, flow, or action tests in `tests/ha/` (see `test_key_exchange_retry.py`). Standalone scripts load code directly to avoid importing Home Assistant and BLE dependencies.

## Changes that communicate with locks

- State the evidence: hardware tested (model and firmware), firmware trace, app capture, or unverified. Update the relevant section of [PROTOCOL.md](PROTOCOL.md) when protocol behavior changes.
- Gate unsupported commands, validate replies, and verify setting/user changes through readback. Report failed or inconclusive verification; do not claim success.
- Keep PINs, passwords, and credential packets out of logs; use the redaction helpers in `utecio/ble/device.py`.
- Serialize requests to each lock and group related commands into one session. Never automatically replay a lock/unlock command that may already have reached the lock.

## Pull requests and documentation

- Keep each PR focused and base it on `main`. Describe the problem, change, tests run, hardware used, and anything untested; link the issue where applicable.
- Update [README.md](README.md) when user-facing features, setup, or options change.
- Keep user-facing text synchronized between `custom_components/ultraloq_ble/strings.json` and `custom_components/ultraloq_ble/translations/en.json`. Additional translations are welcome.
