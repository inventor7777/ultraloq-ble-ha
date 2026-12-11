# Protocol reference

Implementation notes for the Ultraloq BLE integration. For setup, entities and
action examples, see the [README](README.md).

## Model and protocol selection

Known models select an explicit legacy, BT264, or UL3 protocol independently of their feature capabilities. Unrecognized models retain the historical BT264 fallback, but restart and clock writes require an explicitly supported model.

The work-mode framing and auto-lock field corrections apply to all models marked `bt264` in the capability table, including the generic fallback for unknown models. Non-`bt264` models retain their existing layouts. The corrections were derived from official U-Bolt `02.28.0020` firmware; their application to the rest of the `bt264` family still needs hardware validation.

## UL3-BT

API model `UL3-BT` maps to `SmartLockByBle`.

Battery level is byte 4 of the UL3 `GET_BATTERY` reply (no separate status byte).

## Audit logs

### Pagination

Reads use at most ten records per BLE request to avoid the firmware's 256-byte
transmit-buffer overflow. Larger limits use the firmware's `0x4c` index lookup
to check contiguous pages. Overlapping records are removed by index, preserving
identical records and shared timestamps; the returned `sequence` counts across
the whole result while `raw` retains the actual per-page wire data. The default
remains 15 records. The request explicitly includes every nonzero event type,
including the stored `0x10` lockout-mode event omitted by the firmware default.

If new activity changes the log during pagination, the action asks you to retry.
Some dense timestamp groups or clock changes cannot be reached through the
firmware's ten-record windows; the action reports that limitation and returns
no partial success. It never advances past an unverified gap. Models lacking
the index query can still try a newest-record read with `limit` at most ten;
pagination and time anchors require the index query.

### Response fields

Optional `limit` selects 1–1024 records; `before` selects an inclusive date/time
cutoff in the lock's local clock. Returned timestamps reflect that clock, which
may be inaccurate. `history_exhausted` means the lock reported no older records or the reader reached
the oldest possible slot in the verified ring window;
`limit_reached` means the requested count was returned. Unknown event codes,
source bytes and arguments are preserved numerically alongside raw record bytes.

### Event codes

Event names traced in original U-Bolt firmware 02.34:

| Code | Event |
| --- | --- |
| `0x10`, source `0x0e` | `lockout_enabled` |
| `0x21` | `unlock_authorized` |
| `0x22` | `unlock_denied` |
| `0x23` | `lock_authorized` |
| `0x24` | `lock_denied` |
| `0x25` | `unlock_blocked` (lockout-mode event; its traced path broadcasts rather than stores it) |
| `0x26` | `auto_lock` with source 6, `manual_lock` with source 7, otherwise `locked` |
| `0x27` | `manual_unlock` with source 7, otherwise `unlocked` |

Authorization means the request was accepted before motor operation; it does not
confirm the bolt moved. Source meanings above apply only to those state events;
source 6 is not labeled auto-lock for every event. Other codes stay `unknown`.

### Authentication and user IDs

Authorization records (`0x21`–`0x24`) also return `authentication_method`
(`pin`, `fingerprint`, `bluetooth`, or `unknown`) and the numeric `user_id`.
Verified wire sources are `0x80`, `0x81`, and `0x83` respectively. An unidentified
user (`0xffffffff`) returns `user_id: null`; valid IDs, including zero, are
preserved. Manual/auto-lock and unknown events return both fields as `null`, so
a zero argument is not mistaken for user zero. The live-only blocked event can
decode its method, but its user ID remains unset. Names need a separate user
lookup. The HA action fills `user_name` from the cloud `/device/lock/user`
directory, matching its numeric `uid` within the selected lock. The BLE parser
initially returns `user_name: null`. Only IDs and display names are cached in
memory, per configuration entry and lock, for one hour; reload clears the cache.
A successful refresh replaces the directory, including removed or renamed users.
Failed refreshes retain cached names, retry no sooner than one minute later, and
never prevent returning the BLE logs. Initial lookup failures, absent names and
local-only installations leave `user_name: null`. No lookup is needed for records
without a user ID. The lookup has a 15-second overall timeout. Directory names
reflect the latest fetched directory, not necessarily the name at event time.
Raw `source`, `argument`, and record bytes are kept. The directory endpoint and
`uid`/`name` fields are identified from the app; authenticated lookup compatibility
still needs live verification.

### Completion and compatibility

Transfers time out after 60 seconds without a new valid record; the timeout
reports how many records arrived. Rejected commands, invalid records and
incomplete transfers produce an error instead of a partial success.

The record format was traced in original U-Bolt / U-Bolt Pro firmware. Other
models using BT264, including an unrecognized Bolt SE model, can try the same
reader without an extra option; their compatibility remains unverified. The
response includes `firmware_verified_model` to distinguish the traced model
family. Original UL3-BT, UL1 and UL300 use different protocols and are rejected
before connecting.

## Passive advertisements

Locks using the BT264 E1 manufacturer-advertisement format can update locked/unlocked
state without a BLE connection. This was verified with original U-Bolt / U-Bolt Pro
firmware 02.34 and manual-operation captures; other BT264 models are accepted only
when they send the same validated packet layout. Original UL3-BT is excluded.
Checksum-valid E0 bolt events request a status refresh once per distinct event,
rather than applying potentially retained event state. E1 fault indications report
jammed state. Valid E1/E0 packets delivered by HA refresh Last Successful
Communication using their reception time; cached packets cannot replace newer
communication or state. HA may suppress unchanged advertisement callbacks, so
this sensor is not an every-packet counter. Regular polling remains as a fallback
for missed advertisements and settings. Advertisements are plaintext and are not
authenticated lock responses.

## User, PIN and fingerprint management

User listing and PIN changes/removal are exposed for original U-Bolt Pro locks.
PIN writes are gated by model capabilities, strict response validation and
readback, without a firmware version allowlist. Fingerprint and user
creation/deletion operations remain research only. Static tracing in
original U-Bolt / U-Bolt Pro firmware 02.34 identifies the following paths;
other models have separate app handlers and need their own verification.
Payload integers are little-endian, following an authenticated admin session.

| Command / reply | Payload | Behavior |
| --- | --- | --- |
| `33` / `b3` | UID u32, PIN word u32, flags u32, extra u16 | Creates a user or updates an existing UID; send all 14 bytes |
| `35` / streamed `b5` | UID u32, finger selector u8 | Enrolls one of two fingers for an existing user, with six capture stages |
| `34` / `b4` | UID u32, selector u8, template bytes | Imports a template on the sensor driver that supports it |
| `3f` / `bf` | UID u32, enable u16, optional type u16 | Enable=1 clears the disabled flag; other values disable the user |
| `3c` / `bc` | UID u32 | Deletes that user, both fingerprints and schedules; reserved UIDs require separate handling |
| `49` / `c9` | UID u32 | Reads one user's settings; empty payload/UID zero enumerates users |

PIN words encode `(digit_count << 28) | int(pin)`, preserving leading zeros.
User readback includes the encoded PIN, so raw directory replies must not be
exposed in diagnostics. User names are held separately in the app/cloud directory.
The traced store holds 50 user records. `31` is the initial-registration/identity
verification path, not the ordinary add-user command.

A PIN update replaces the entire flags word and can remove auxiliary schedules;
clients must preserve existing settings. Finger enrollment deletes an occupied
slot before replacement, so failure may destroy the previous template. B5 replies
contain status, total u32 and stage u32. The final successful progress reply is
sent before metadata persistence, with no separate proven durable-commit reply;
a future implementation needs streaming progress and readback. No safe BLE
cancellation path was established.

The app declares cloud user creation, PIN updates and fingerprint-metadata upload
endpoints. Protected method bodies still prevent confirming UID allocation, exact
cloud write payloads, operation ordering and rollback. Local write compatibility
and cloud reconciliation have not been tested on hardware.

### Implemented PIN update sequence

The action serializes admin login, a complete validated user-directory
read, PIN write, permission restoration, and single-user readback in one BLE
session. `33` receives the original upper flags with low type byte forced to two;
this takes the `a628` branch that skips `107d8` and retains auxiliary schedules.
`3f` immediately restores the original low type and disabled bit without changing
schedules. The extra field for original type three remains untouched by the
intermediate type-two write and is compared after restoration. Readback must
match the original record exactly except for the requested PIN word, including
flags, the serialized word at offset16, fingerprint bits and the optional extra.
PIN removal writes the no-PIN sentinel `ffffffff`; it does not delete the user.

This is not atomic firmware support. The restore is attempted even if the write
acknowledgment is lost or rejected. An interrupted operation, cancellation, or
permission readback mismatch also triggers one fresh-session restoration attempt
and permission readback. A per-lock user-operation lock remains held through
fresh-session recovery so queued PIN actions cannot snapshot temporary permissions
and user listing cannot expose them. Disconnected/powered-off devices can still retain
partial settings, and failed operations must not report success. A valid
final readback can establish success despite a lost intermediate acknowledgment.
The owner, reserved UIDs and active login UID are excluded. New user creation is
not performed, and cloud credential synchronization remains separate.

C9 directory frames are parsed incrementally with CRC, total, ordinal, UID and
layout validation. Empty reads use an empty payload, not UID zero: the firmware's
UID-zero branch changes its reported total to one. The enumeration routine
`5f08` stops if it encounters an empty storage slot; a timed-out/incomplete stream
is rejected and blocks a dependent write. No guessed cloud roster substitutes
for a complete local directory. Credential packets are excluded from plaintext
debug logging; the redaction checkbox controls response projection only.


## Local setup and discovery

Local entries store address, exact model, name, decoded PIN, numeric user ID and
optional wake address separately from the raw account API records. They build the
same BLE lock objects and use the existing per-model protocol/capability tables.
No account token or account password is needed for BLE session key negotiation.
The owner UID observed on U-Bolt Pro, U-Bolt Z-Wave, UL3-BT and Lever is
`f0000000`; this is a default with an override, not a universal identity guarantee.

HA’s manifest Bluetooth matchers start native configuration flows from recognized
names, the lock service UUID, or manufacturer `000d` with the Ultraloq prefix.
The flow validates the advertisement, rejects devices already present in any
account/local entry, sets the address as its discovery unique ID and asks the user
to choose account or local setup. No private scanner or background GATT probe is
started by discovery. Manual setup uses HA’s connectable discovery cache.

Local credential validation uses `20` followed by `50` for session protocols;
original UL3 uses password-only `20` followed by payload-only `43`. Both replies
must validate, including CRC, and the read must return a supported status/battery
value. No control, registration, time-write or user-write command is issued.
This tests the credentials against the chosen protocol, but cannot establish an
exact hardware variant when multiple models share the same protocol.
