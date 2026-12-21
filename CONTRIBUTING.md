# Contributing

Thanks for helping improve Ultraloq BLE. This integration drives real door locks, and most contributors can test on only one or two models, so the most useful thing a report or pull request can do is say exactly which lock it was tried on.

## Reporting bugs and requesting features

Use the [issue templates](https://github.com/inventor7777/ultraloq-ble-ha/issues/new/choose). For bugs, include:

- the lock model and firmware version (the Model and Firmware Version sensors show both)
- how Home Assistant reaches the lock: built-in Bluetooth, USB adapter, or ESPHome proxy
- whether the entry was set up through a Xthings account or directly over Bluetooth
- debug logs from Home Assistant startup to the failure

Debug logs redact PINs and passwords, but they still contain MAC addresses and lock names. Remove anything you would rather keep private. Action responses with **Redact PINs** unchecked contain real PINs; leave them out of issues.

## Development setup

The integration is the `custom_components/ultraloq_ble/` folder. To try a change on a real lock, copy that folder into your Home Assistant config directory and restart Home Assistant (a reload is not enough when `manifest.json` changes).

For the tests:

```sh
python -m venv .venv && source .venv/bin/activate
python -m pip install -r tests/ha/requirements.txt
python -m pip install "ruff>=0.16,<0.17"
```

CI uses Python 3.14 for the Home Assistant tests. The root `requirements.txt` is not needed for testing.

## Tests

There are two suites, and CI runs both on every pull request:

```sh
# Standalone scripts: no dependencies, must work on Python 3.11
for test in tests/test_*.py; do python "$test"; done

# Home Assistant tests
python -m pytest -q tests/ha --timeout=30
```

Where a new test goes:

- `tests/test_*.py` for pure logic such as payload builders and parsers. Each file is a plain script using only the standard library and `assert`. Because importing the package would pull in Home Assistant and bleak, these scripts load the function under test straight from its source file; copy the pattern from `tests/test_autolock_payload.py`.
- `tests/ha/` for anything involving BLE sessions, entities, the config flow or actions. BLE is mocked; see `tests/ha/test_key_exchange_retry.py` for a small example.

A bug fix should come with a test that fails without the fix.

## Linting

```sh
ruff check
ruff format
```

CI does not run Ruff, and `ruff check` currently reports some existing findings. Keep the files you touch clean rather than fixing unrelated ones in the same pull request.

Pull requests are also validated by [HACS](https://github.com/hacs/action) and [hassfest](https://developers.home-assistant.io/docs/creating_integration_manifest/), which check `manifest.json`, `hacs.json`, `strings.json` and `services.yaml`.

## Code layout

- `custom_components/ultraloq_ble/utecio/` is the lock library (framing, crypto, sessions, commands). It does not import `homeassistant`.
- The files one level up are the Home Assistant layer: entities, config flow and actions.
- A lock model has a **protocol** (how bytes go over the air: `MODEL_PROTOCOLS` in `utecio/protocol.py`) and **capabilities** (which features it has: `known_devices` in `utecio/__init__.py`). Adding or fixing a model usually means touching both. Entities and commands are created only when the capability is set.

## Changing what is sent to a lock

- Say in the pull request how the behaviour was established: tested on hardware (model and firmware), traced in firmware, captured from the official app, or untested. `PROTOCOL.md` records this for every feature; update the relevant section in the same pull request.
- A new write needs a capability gate, validation of the lock's reply, and a readback confirming the new value. If the write cannot be confirmed, report an error.
- Keep PINs, passwords and credential packets out of logs. Use the redaction helpers in `utecio/ble/device.py`.
- Locks accept one BLE connection at a time. Queue related requests into one session instead of connecting per command.

## Documentation and translations

- Update `README.md` when entities, actions, setup steps or options change.
- Add new user-facing text to both `strings.json` and `translations/en.json`; the two files are identical. Other languages are welcome but optional.

## Pull requests

- One change per pull request, branched from `main`.
- Describe the problem, the change, how you tested it (commands run, lock model and firmware), and what you could not test.
- Link the issue it fixes, if there is one.
