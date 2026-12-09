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
