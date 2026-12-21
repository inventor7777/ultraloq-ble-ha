# Ultraloq BLE

Home Assistant custom integration that drives real door locks over BLE. A wrong byte can leave a door unlocked or a user record damaged, and no agent run has a lock attached: label every protocol claim by its **evidence** (hardware-verified, firmware-traced, or unverified), the way `PROTOCOL.md` does.

## Where things live

- `custom_components/ultraloq_ble/utecio/` is the lock library: framing, crypto, sessions, commands. It stays free of `homeassistant` imports. The files one level up are the Home Assistant layer (entities, config flow, services).
- A model has two independent properties. Its **protocol** (wire behaviour: legacy, BT264, UL3) comes from `MODEL_PROTOCOLS` in `utecio/protocol.py`. Its **capabilities** (which features exist) come from `known_devices` in `utecio/__init__.py`. Supporting a model means an entry in each; gate every command and entity on a capability, and put wire differences in the protocol class.
- Unknown models fall back to BT264 for reads. Restart, clock writes and user/PIN writes require an explicitly listed model.

## Docs to keep in step

- `PROTOCOL.md` is the reference for wire formats, audit logs, passive advertisements, user/PIN management and local setup. Read the matching section before changing any of those, and update it in the same change, with its evidence.
- `README.md` is the user manual. Update it when entities, actions, setup steps or options change.
- `strings.json` and `translations/en.json` are kept identical; edit both. The other languages cover only a subset, so add a key there only with a real translation.

## Tests

Two tiers, both run by `.github/workflows/tests.yml`; take the commands from there.

- `tests/test_*.py` are standalone scripts on bare Python 3.11 with nothing installed: stdlib only, plain `assert`, each run as `python tests/test_x.py`. They load the function under test from source with `ast` + `exec`, because importing the package pulls in Home Assistant and bleak. Use this tier for pure logic (payload builders, parsers).
- `tests/ha/` is pytest on the Home Assistant harness, with BLE mocked at `establish_connection` and `UtecBleRequest._get_response`. Use it for anything touching sessions, entities, the config flow or services.

CI runs no linter. Run `ruff check` and `ruff format` (config in `.ruff.toml`) on the files you touch before committing.

## Writing to a lock

- A new write command ships with a capability gate, strict validation of the reply (including CRC), and a readback that confirms the new state. A failed or unconfirmed write reports an error.
- PINs, passwords and credential-bearing packets reach logs only through `_redacted_password` / `_redacted_bytes` in `utecio/ble/device.py`. User-directory replies contain encoded PINs, so treat them as credentials in logs, diagnostics and service responses.
- Locks accept one BLE connection at a time and drop it readily. Batch related requests into one session through the protocol's `queue_*` methods instead of opening a connection per command.
