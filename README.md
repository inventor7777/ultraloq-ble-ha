<h1 align="center">Ultraloq BLE</h1>

<p align="center"><b>Control your Bluetooth capable U-Tec locks locally and natively in Home Assistant.</b>
</p>

---

This is a [forked](https://github.com/maeneak/utecio-ha) Home Assistant custom integration for Ultraloq / U-Tec / Xthings BLE locks.

I really wanted to have local control over my U-Bolt Pro locks, and the original integration wouldn't even start the config process. So I forked it and fixed the biggest bugs, then did extensive testing and iterating with the help of Codex. In addition to extending lock support, battery, door, and sound status are now first-class entities, along with full controls for auto-lock and lock mode. This integration should have all of the original features for non U-Bolt Pro locks, *plus* full support for the U-Bolt Pro locks and Ultraloq UL3-BT (SmartLockByBle) lever locks.

## Requirements

- Active (GATT) Bluetooth support in Home Assistant, whether through [your host's built in Bluetooth](https://www.home-assistant.io/integrations/bluetooth/), a [local USB adapter](https://a.co/d/09RioHgV), or an [ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy/).
- For account setup: internet access and a Xthings (U-tec) account.
- For fully local setup: the lock’s owner PIN and exact model. No cloud login is needed.

## Features

Entities currently exposed per lock (when supported by your lock):

- `lock.name_of_lock`
- `sensor.battery_level`
- `sensor.cloud_battery_level` (optional, requires enabling cloud polling)
- `sensor.autolock_time`
- `sensor.autolock_mode`
- `sensor.last_successful_communication`
- `sensor.model`
- `sensor.firmware_version`
- `binary_sensor.door`
- `binary_sensor.sound`
- `select.lock_mode`
- `switch.mute` (`mdi:volume-mute`; on means sounds are muted)
- `button.rescan`
- `button.restart`

Actions:

- `ultraloq_ble.refresh_locks`: refreshes cached lock metadata from the cloud and reloads the integration.
- `ultraloq_ble.get_device_information`: queries all supported information from a selected lock over BLE.
- `ultraloq_ble.set_device_time`: sets a selected lock's clock from Home Assistant's local time or a supplied date and time.
- `ultraloq_ble.set_device_autolock`: configures auto-lock time, door-sensor mode, and enabled state, or sends a manual hex payload.

Important Bluetooth note:

- Passive advertisement-only proxies are not enough for lock control
- Shelly Bluetooth proxy sightings can help discovery, but active GATT connectivity is what actually matters for operating the lock
- If HA decides that the advertisement is not connectable, it will cause status updates and lock controls to fail

## Install

You can install using Marketplace:

[![Open your Home Assistant instance and open a repository inside the Home Assistant Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=inventor7777&repository=ultraloq-ble-ha&category=integration)

Or manually:

1. Open your Home Assistant config directory.
1. Create `custom_components` if it does not already exist.
1. Copy the `custom_components/ultraloq_ble/` folder from this repository into your Home Assistant config directory.
1. Restart Home Assistant.

## Setup

Restart Home Assistant after installing or updating the integration so Bluetooth
loads its automatic-discovery matchers. Reloading the integration alone is not
enough. Wake a nearby lock after the restart if its discovery card has not appeared.

Add **Ultraloq BLE** under Settings → Devices & services, or select **Configure**
on a discovered lock. Both routes offer native Home Assistant setup choices:

- **Use a Xthings (U-tec) account:** imports the account’s locks and Bluetooth
  credentials, as before. Existing account entries continue to work.
- **Connect directly over Bluetooth:** select a nearby lock or enter its MAC
  address manually, then enter its name, exact model and owner PIN. A discovered
  lock’s address is prefilled. Keep leading zeros in the PIN.

Local setup defaults to owner user ID `4026531840` (`0xF0000000`), observed on
U-Bolt Pro, U-Bolt Z-Wave, UL3-BT and Lever locks. **Advanced** allows a different
user ID and a known wake address. Wake addresses are optional and are not paired
automatically. Select **UL3-BT (original)** for the original UL3-BT; choose the
second-generation model separately. A generic advertisement such as `U-Bolt`
cannot distinguish every hardware variant, so select the exact model yourself.

Before saving local setup, the integration authenticates and reads status (or
battery on the original UL3-BT), plus supported settings and identification in
the same Bluetooth connection. Optional read failures do not block setup. The
loaded entry immediately uses these readings and polls again at its configured
interval. It does not unlock, register, reset or change users. Wake the lock and close the phone app if connection testing fails. An
active Bluetooth adapter or proxy is required; passive-only sightings cannot
provide a connection. Use **Reconfigure** on a local entry to update its PIN or
model later; the PIN must be entered again for validation.

A lock cannot be added twice through different setup methods. Account imports
skip locks already configured locally; `refresh_locks` refreshes account entries
and leaves local entries alone. Local entries retain BLE features supported by
the model, but do not offer cloud battery readings or cloud user-name lookups.
Local setup does not provision a factory-reset lock; it needs an existing user
identity and credential accepted by that lock.

Each entry has its own Bluetooth poll interval. Local entries contain one lock,
so they do not offer poll spacing. Account entries can offset the initial and
resumed polls of their locks using **Poll Staggering Delay**. This
setting does not coordinate separate entries, Bluetooth adapters or proxies.

## Notes

### Speed and Reliability

This integration relies on a direct, active BLE connection to the lock. Ultraloq locks are VERY stingy about BLE connections, even with the offical WiFi bridge. This means that updates may occasionally fail, and the update speed will be much lower than a normal Zigbee/WiFi lock. It is highly recommended that you do **not** use the Ultraloq Wi-Fi bridge at the same time, as it fights for the GATT connection.

For locks with a known wake receiver, a connectable advertisement heard in the last five seconds allows a direct connection. Otherwise, the integration wakes the lock first and waits up to ten seconds for a fresh connectable advertisement. If the wake receiver cannot be reached, it still tries a direct connection. Locks without a configured wake receiver keep their existing connection behavior.

### Offline-ish Behavior

Fully local entries never contact the U-tec cloud. Account entries use it for:

- account setup
- credential reauthentication
- manual lock metadata refresh
- optional Cloud Battery Level polling, only when explicitly enabled
- user-name lookups when retrieving audit logs (cached for an hour)

Normal operation such as:

- lock
- unlock
- state updates
- reading battery/autolock/mode values
- setting the auto-lock timer

is intended to happen locally over BLE.

I am working on a local only version, but I am still exploring whether it's viable for normal users.

### Entities

Each lock may expose:

- `sensor.battery_level`: reports High, Medium, Low, or Critical.
- `sensor.cloud_battery_level`: optional cloud-reported battery percentage, named Cloud Battery Level.
- `sensor.autolock_time`: read-only auto-lock delay in whole seconds.
- `sensor.autolock_mode`: reports Immediate or Door Sensor mode. Not created for Lever locks, which report only the auto-lock delay.
- `sensor.last_successful_communication`: timestamp of the last valid, successful BLE response from the lock.
- `sensor.model`: diagnostic model identification from BLE when supported, otherwise the configured model. The original Pro firmware reports the family name `U-Bolt`; this does not change the integration's model capability mapping.
- `sensor.firmware_version`: diagnostic firmware version, initially from cached cloud metadata when present. Local setup reads identification in its initial connection. On other loads, models with model-read support attempt identification after the first successful status poll. Failed identification reads retry on a later poll after a five-minute cooldown; **Get device information** can also retry them. Unsupported or malformed responses retain the existing version.
- `binary_sensor.door`: reports open or closed on models with door-sensor support.
- `binary_sensor.sound`: reports whether lock sounds are enabled on models with mute-mode support.
- `select.lock_mode`: contains only the modes supported by that model.
- `switch.mute`: mutes sounds when on, using admin login followed by a write and confirmation read. It is created for models declaring mute support; the existing Sound binary sensor remains available.
- `button.rescan`: immediately requests fresh state over BLE.
- `button.restart`: reboots the lock over BLE.

Notes:

- Availability is shared across a lock's BLE entities, except the Rescan and Restart buttons, which remain available so recovery can be attempted. Model, Firmware Version, Last Successful Communication, and Cloud Battery Level remain visible independently of BLE availability.
- Capability-dependent entities are only created when the model mapping reports support.
- Protocol support and firmware verification vary by model; see [Protocol reference](PROTOCOL.md#model-and-protocol-selection).

### Cloud Battery Level (optional)

In the integration's **Configure** options, enable **Cloud Battery Level** and choose a cloud poll interval of 6, 12, or 24 hours (default: 12). It is off by default. Enabling it adds a percentage sensor alongside each lock's existing Bluetooth battery-level sensor, with the `mdi:battery-plus-variant` icon.

Each refresh performs a U-tec cloud login and fetches the account's device metadata once for all locks. It does not reload the integration or change BLE polling. Cloud failures leave BLE control unaffected and retain the last successful reading. The sensor's `last_successful_cloud_fetch` and `cloud_update_success` attributes show whether that reading may be stale. With no successful reading, the state is unknown; missing values and invalid percentages (including `-99`) are also unknown. Zero percent is accepted unless the same cloud response's categorical `battery` level is Medium or High; some locks report `0` alongside a High level, so that contradictory zero is reported as unknown.

The percentage is whatever the cloud reports; a successful fetch does not guarantee a recent measurement from the lock or bridge. The sensor remains available independently of Bluetooth.

If the sensor is unknown despite a successful fetch, its `cloud_battery_status` attribute distinguishes `percentage_missing`, `percentage_invalid`, `percentage_zero_contradicted` (0% reported alongside a Medium or High cloud level), and `device_not_returned` (no matching cloud device). A usable reading reports `percentage_valid`. After a failed fetch, this status describes the last successful response.

### Actions

`ultraloq_ble.set_device_autolock` configures auto-lock locally over BLE. After a successful write, it reads the setting back from the lock and immediately updates `sensor.autolock_time` and `sensor.autolock_mode`.

- `device_id`: lock to configure.
- `duration`: delay before automatically locking.
- `door_sensor`: when enabled, lock immediately after the door sensor reports closed; when disabled, use timer mode.
- `enabled`: turn auto-lock on or off.
- `manual`: optional raw hexadecimal `SET_AUTOLOCK` payload. This overrides `duration`, `door_sensor`, and `enabled`.

`ultraloq_ble.get_audit_logs` reads the newest 15 activity records directly over
Bluetooth. Select a lock in Developer Tools → Actions and run it; the action
returns the records. No extra enable setting is needed, and reading never clears
history. Automations can capture the result with `response_variable`:

```yaml
action: ultraloq_ble.get_audit_logs
data:
  device_id: YOUR_LOCK_DEVICE_ID
response_variable: lock_history
```

Optional `limit` selects 1–1024 records (default: 15); `before` selects an
inclusive date/time cutoff in the lock's local clock, which may be inaccurate.
The result includes event names, authentication methods and user IDs when known,
plus the raw records. `user_name` is filled from U-tec’s user directory when
available. The directory is fetched on the first audit read that needs a name
and cached per lock for an hour. Cloud lookup failures leave the BLE logs usable,
with cached names or `null`; local-only installations return `null`. Reloading
the integration clears the cache.

Larger reads are paginated. Some timestamp boundaries cannot be paginated safely; those produce
an error instead of a partial result. Transfers time out after 60 seconds without
a new valid record.

The reader is verified for the original U-Bolt / U-Bolt Pro firmware. Other BT264
models can try it, but compatibility remains untested. Original UL3-BT, UL1 and
UL300 are unsupported. See [Audit logs](PROTOCOL.md#audit-logs) for event codes,
response fields, pagination details and model limitations.

### Users and PINs (original U-Bolt Pro)

- `ultraloq_ble.get_users`: lists users stored in the lock, including IDs, names
  when available, PIN presence, enabled state and permission flags.
- `ultraloq_ble.set_user_pin`: sets or changes a PIN for an existing user ID.
- `ultraloq_ble.remove_user_pin`: removes only the PIN; retains the user record,
  permissions, schedules and fingerprints.

Use **Get users** to find the ID, then select it in the PIN action. PIN writes
require an original `U-Bolt-Pro` model and a complete, validated user-directory
response; Wi-Fi/Z-Wave variants and other models are not enabled. There is no
firmware version allowlist.
Owner/reserved IDs and the current login user's ID cannot be modified.
PINs must contain 4–8 digits. In YAML, quote them to preserve leading zeros.
Overlaps with other users' PINs are rejected because anti-peep entry can match
substrings. Every successful write is checked by reading the user settings back.

All three actions have a **Redact PINs** checkbox, enabled by default. Uncheck it
when you need PINs returned in the response. Debug logs keep credentials redacted.
Unredacted responses and the PIN inputs to write actions may be retained in HA
scripts/automation traces. User names reuse the cached cloud directory; PIN
operations themselves are local and do not synchronize cloud credential records.

```yaml
action: ultraloq_ble.set_user_pin
data:
  device_id: YOUR_LOCK_DEVICE_ID
  user_id: 8662227
  pin: "009876"
  redact: true
response_variable: pin_result
```

These actions do not create/delete users or enroll fingerprints. Changes retain
schedules by using a two-command update and restoring the original user type.
If communication or power fails between those commands, settings may be partially
changed. The action attempts permission recovery and reports an error; if recovery
cannot be verified, check the affected user's permissions before retrying. If the firmware stops partway through a directory listing, the action
fails rather than returning an incomplete list or proceeding with a PIN write.

### Known Limitations

- Bluetooth quality matters a lot. Weak or non-connectable advertisements will cause timeouts or unavailable entities. You will need active-capable Bluetooth nodes very close to each lock.
- Some lock models may still need extra command or capability tuning.
- State updates after a lock or unlock are very slow and dependent on refresh interval. Perhaps there is a way to subscribe to Ultraloq BLE pushes, but I do not have the tools to reverse engineer such a thing.
- Shelly Bluetooth proxies are incapable of starting an active GATT BLE connection, so you will need either a USB Bluetooth adapter or an ESPHome device with `active: true` enabled in the Bluetooth configuration.
- There is a Bleak depreciation warning in the debug logs. I am aware of this but I'd like to get the rest of the implementation stable before attacking that.
- Some locks randomly go offline due to them not responding to `ADMIN_LOGIN`. This is caused by a bug in the lock firmware itself. I was able to use an AI agent to modify the firmware and fix it, but it's not for the faint of heart.

### Lock shows up but will not operate

Check:

- the lock is in Bluetooth range
- your Home Assistant Bluetooth adapter or ESPHome proxy can make active connections
- the lock is not only being seen as `connectable: false`
- Unsupported device, in which case you could try reporting an issue here

*Full disclaimer: Most of the improvements from the original were by GPT 5.6 Sol and GPT 5.4 Codex. However, I personally use this integration and I am happy with it, so I am sharing it in case it could be useful to anyone else.*

### Passive Bluetooth state updates

Compatible BT264 locks can update locked/unlocked or jammed state from Bluetooth
advertisements without opening a connection. This is verified on original U-Bolt /
U-Bolt Pro firmware 02.34; original UL3-BT is excluded. Valid advertisements also
update Last Successful Communication, although HA usually suppresses unchanged packets.
Regular polling remains a fallback for missed advertisements and settings.
Advertisements are plaintext and unauthenticated. See
[Passive advertisements](PROTOCOL.md#passive-advertisements) for decoding and
freshness rules.
