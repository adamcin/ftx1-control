# ftx1-control

An independent, **experimental** native macOS command-line toolchain for ordinary
Yaesu FTX-1 memories. No Windows, Wine, virtual machine, or Yaesu executable is
needed. Uses documented ASCII CAT commands and the radio's USB serial interface.
It is **not** a complete ADMS-19 replacement. On one physical radio, one occupied
memory's FM frequency/name/CTCSS programming passed read-back, front-panel
comparison, and power-cycle persistence; restoring its original LSB record also
passed read-back. This is limited hardware validation, not validation of every
field, channel, firmware version, or failure path. See the evidence below.

## Implemented in this version

- Offline CSV validation and inspectable CAT write plans.
- USB serial port listing without opening ports.
- Explicit query-only identification and partial memory snapshots.
- Tone-aware CSV export, with explicit permission to change MAIN memory selection.
- Experimental updates of **existing, occupied** ordinary memory slots, with
  pre-write backups, a durable operation journal, and per-channel read-back verification.
- Frequency, 12-character name, mode, simplex/plus/minus shift, CTCSS, DCS,
  explicit split TX frequency, and RX/TX clarifiers.

No firmware flashing, arbitrary CAT console, transmit/PTT command, memory
deletion, new-slot creation, global menu programming, ADMS file compatibility,
memory groups, PMS, QMB, emergency channels, or special 5 MHz memories.
This is a CSV/terminal workflow, not an ADMS-like graphical editor.

## Setup on this Mac

Python 3.11+ is required. Install only into the project virtual environment:

```sh
cd /opt/code/src/github.com/adamcin/ftx1-control
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/ftx1 validate examples/memories.csv
.venv/bin/ftx1 plan examples/memories.csv
.venv/bin/ftx1 ports
```

These commands do not connect to the radio. `ports` enumerates USB/serial metadata;
it never probes devices. Nothing is installed globally or in `/opt/code/bin`.
The example frequencies are illustrative, not a local repeater directory or
permission to transmit. Edit CSVs in a plain text editor or spreadsheet, retaining
the exact header. Frequencies are integer **Hz**, not MHz; channel numbers can be
zero-padded. `ctcss_hz` and `dcs_code` are required even when tone mode is `off`.
Names containing semicolons/control characters are rejected, not truncated.

### USB driver

Yaesu's Windows package is not a driver to translate or run on macOS. The FTX-1
has a Silicon Labs CP210x dual USB/UART bridge. Silicon Labs separately provides
a [CP210x macOS VCP driver](https://www.silabs.com/software-and-tools/usb-to-uart-bridge-vcp-drivers).
On the development Mac, the existing Apple `AppleUSBSLCOM` driver exposes both
CP2105 interfaces, and CAT-1 identification works without an additional driver.
If the radio is not exposed as serial devices, use the manufacturer's current,
signed Mac installer and its instructions. Confirm support for your exact macOS
version and bridge before installation. This project neither installs a driver
nor changes system security settings. Do not disable SIP or reduce startup security
on the strength of this README.

## Safety: before connecting the radio

**A USB connection is not a firmware update**, and this program contains no
firmware-update commands. The realistic hazards are unintended RF transmission
from control-line/PTT configuration, unwanted tuning/selection changes, and
overwritten or partially programmed memories. It is not possible to promise
zero risk from opening a serial port.

Before any live command:

1. Before any memory-writing test, make a separate **radio-native microSD backup**
   using the radio's documented backup procedure. Keep the original unchanged.
   Query-only identification does not require an inserted card or backup.
   A backup is also recommended before selection-changing exports. This tool's
   backups cover only selected supported fields, not every setting the radio stores.
2. With the radio disconnected from USB, enable **TX INHIBIT** on the front panel.
   Disable VOX, RPTT SELECT (RTS/DTR), and PC KEYING in the applicable modes/presets.
   Disconnect/disable external amplifier and automatic keying/control equipment.
   Consult the radio manual rather than guessing menu names or routing.
3. Use a known USB data cable and identify **Enhanced / CAT-1**, not Standard /
   CAT-2 (the latter can route RTS/DTR to PTT/keying). Do not infer this from an
   interface suffix alone. `ports` reports device descriptions and USB IDs but
   cannot prove which interface you selected.
4. Close ADMS, rig controllers, loggers, and anything else using CAT. Match the
   radio's CAT-1 baud and stop bits; defaults here are 38400, 8N1. Start with
   Auto Information off (power cycling clears AI per the CAT manual).

The program requests DTR and RTS **deasserted before opening**, disables all
hardware/software flow control, requests an exclusive port lock, and checks for
`ID0840;` and the actual TX INHIBIT menu flag (`EX0305121;`). Drivers/OSes can nevertheless
briefly assert lines during opening, before any software query can protect you.
Front-panel preparation matters. Do not attach digital audio/PTT software during
initial testing. No antenna connected is not a substitute for TX INHIBIT.

## First live test: queries only

These examples are **manual instructions**, not commands executed during setup.
Replace `/dev/cu.YOUR_CAT1` with the verified Enhanced port:

```sh
.venv/bin/ftx1 probe --port /dev/cu.YOUR_CAT1 --ack-serial-risk
.venv/bin/ftx1 snapshot --port /dev/cu.YOUR_CAT1 --ack-serial-risk \
  --channels 1,4-6 --output first-query-snapshot.json
```

`probe` sends only `ID;`, `RI0;`, `EX030512;`, and `AI;`. `EX030512;` reads the
TX INHIBIT menu flag; it is not a menu-setting command. The idle/receive field in
`RI0;` does not establish whether the configured inhibit flag is enabled.
`snapshot` additionally sends
`MRnnnnn;`, `MTnnnnn;`, and `MZnnnnn;`. Neither issues a setter, changes selection,
or disables AI. A snapshot omits stored tone values and **is not a restorable
full-radio backup**. Choose channels you know are occupied. Any rejection,
timeout, malformed reply, wrong identity, or unexpected data aborts; `?;` is not
silently treated as an empty channel. Outputs are never overwritten.

## Tone-aware export

The documented tone query addresses the currently selected side, not an arbitrary
memory number. Export consequently **changes MAIN memory selection**. Set MAIN
to an ordinary occupied Memory channel on the front panel, keep TX INHIBIT on:

```sh
.venv/bin/ftx1 export --port /dev/cu.YOUR_CAT1 --ack-serial-risk \
  --allow-selection --channels 1,4-6 --output memories.csv
```

It selects each requested channel, verifies selection, reads CTCSS/DCS indexes,
and restores the original MAIN channel when the connection remains synchronized.
If the connection fails, no speculative restoration commands are sent: inspect
the radio manually. Export is not described as query-only.

## Experimental write workflow

**Do not write as your first hardware test.** First compare query snapshots
and tone-aware exports with the front panel. Keep an independent microSD backup.
For initial write testing, choose one expendable, already occupied slot.

```sh
cp memories.csv edited.csv
# Edit edited.csv; retain only the occupied slot(s) you intend to change.
.venv/bin/ftx1 validate edited.csv
.venv/bin/ftx1 plan edited.csv
.venv/bin/ftx1 apply edited.csv --port /dev/cu.YOUR_CAT1 \
  --ack-serial-risk --allow-selection --ack-microsd-backup \
  --experimental-write --confirm WRITE --backup-dir ./backups
```

`apply` rejects unreadable/unoccupied slots rather than inventing an empty-record
format. On a new radio, first create the intended slots using the front panel;
this version cannot populate a completely empty memory bank by itself.
It backs up **all target slots before any memory write**. The private
timestamped directory contains the offline plan, raw before/after query records,
a tone-aware `before.csv`, and a flushed `journal.jsonl`. An exported CSV cannot
represent unsupported fields; the external radio-native backup remains essential.
Each slot is verified through real MR/MT/MZ and tone queries before proceeding.
After backing up, `apply` preflights VFO-to-Memory transitions before any `MW`.
The observed MAIN firmware 01-10 accepts `VM000;` for VFO mode but rejects
`VM011;` for Memory mode despite the CAT reference. This tool re-enters Memory
mode by selecting the known occupied channel with `MC0nnnnn;`, then verifies both
mode and channel. Already-correct selections are not redundantly set. No blind
fallback, swap command, or automatic retry is used after a rejected command.
Unlisted slots are not intentionally written. No automatic retry or rollback is
performed after an error; either could compound partial changes. A journal entry
`write-intent` without `verified` means the slot's final state is **unknown**.
Backup files and journal remain available after failure.

The tone-write sequence temporarily changes MAIN's VFO frequency, mode, shift,
clarifiers and tone registers. **It does not restore prior VFO contents**; it
restores the original MAIN memory selection on success. Other per-channel state
not represented by this tool may change during the VFO-to-memory transfer.
Do not operate the front panel concurrently. TX INHIBIT is rechecked before
every setter, but this is not an interlock against another operator or program.
No command re-enables transmission.

Read-back is not a transaction or proof of non-interference with every radio
setting. After the first controlled write, compare the target and neighboring
memories on the display, power-cycle, and re-export before relying on it.
Restore broader settings using the radio-native backup if needed.

## Checks and evidence

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

Tests exercise the actual framing/transport/workflow against an in-memory serial
radio simulator, including silent setters, fragmented replies, tone persistence,
read-back failure, backups, rejected/unoccupied slots, and permission gates.

On 2026-11-30, query-only identification on a physical FTX-1 passed at 38400 baud,
8N1 using the USB Enhanced/CAT-1 interface and existing Apple driver. Observed
responses were `ID0840;`, `RI00000000;` (idle/receive), `EX0305121;` (TX INHIBIT
menu ON), and `AI0;`. This exposed and corrected an initial guard that incorrectly
required RI's operating-status field itself to report inhibit. Regression tests
now distinguish the menu flag from operating status and reject transmit activity
or an OFF/malformed inhibit flag.

No selection-changing or memory-writing commands were sent during that first test.

On 2026-12-03, the same connection was used for a controlled single-slot test
after the operator confirmed separate radio-native memory and menu backups and
the transmit safeguards. Reported firmware: MAIN 01-10, DISPLAY 01-07, SDR 01-05,
DSP 01-05.

| Check | Result |
| --- | --- |
| Original occupied slot 001 | 6.999820 MHz LSB, blank tag, tone off |
| Query snapshot and current-slot tone export | Passed; CTCSS 100.0 Hz / DCS 023 registers captured |
| Mode transitions | `VM000;` accepted, `VM011;` rejected, `MC000001;` verified to re-enter Memory mode |
| Controlled program | 146.520000 MHz FM, `MAC TEST`, simplex, tone encode 88.5 Hz |
| Immediate read-back and independent reconnect/export | All requested supported fields matched |
| Operator's front-panel comparison | Memory 001, frequency, FM, name, ENC and 88.5 Hz matched |
| Operator power cycle, followed by independent export | All requested supported fields persisted |
| Restore original supported fields | Immediate read-back and independent reconnect/export matched baseline |

The original path stopped on the rejected mode command before sending `MW`;
queries confirmed the stored MR/MT/MZ data remained unchanged. After the mode-path
fix, both the test write and restoration completed successfully, including
`MW` and VFO-to-memory tone persistence. This differs from reports about other
firmware; do not generalize this result to a different version.

Raw records, before/test/after/restored CSVs, and durable operation journals are
retained locally under ignored `backups/`; they are not published with the source.
The validated source is initial commit `070c2a7` plus the mode-selection,
preflight and regression-test changes accompanying this record.

Limitations: no occupied neighboring slots were available to compare. Multiple
slots, new/empty slots, DCS programming, repeater shifts, explicit split TX,
nonzero/enabled clarifiers, other modes, interrupted writes, and restoration
persistence after a second power cycle were not hardware-tested. The restoration
comparison covers only the CSV's supported fields, not every global/per-channel
setting. No RF output was requested or measured; TX INHIBIT remained enabled and
no transmit command was sent. The native backups remain the broader recovery source.

Protocol sources (consulted 2026-11-30):

- [Yaesu FTX-1 product/download page](https://yaesu.com/product-detail.aspx?Model=FTX-1%20Series&CatName=HF%20Transceivers/Amplifiers).
- [Yaesu CAT reference 2508-C](https://www.yaesu.com/Files/4CB893D7-1018-01AF-FA97E9E9AD48B50C/FTX-1_CAT_OM_ENG_2508-C.pdf):
  USB/PTT precautions and framing, CN/CT and tone tables, CF, MC/VM,
  MR/MT/MW/MZ and RI. A byte-identical reference is available in
  [`cat-ftx1` at e77b599](https://github.com/rzochowski/cat-ftx1/blob/e77b599dbb27eff5b4bd49c01a689989cfcc9495/docs/CAT-FTX1.pdf),
  SHA-256 `e13d573cdd16a80ace3beb9e80d406408192b73c4c1942286d843f69fee2659b`.
- [Independent memory programmer and observed write sequence](https://github.com/ew1abz/yaesu-ftx-1-memory-manipulator/blob/bad68d59d8b1790bf20070101e00443206c19037/doc/memory-write-sequence.md):
  MW alone loses stored tones; AM requires a verified selected target.
  These hardware observations are **upstream reports, not validation of this tool**.
- [Hamlib FTX-1 memory implementation](https://github.com/Hamlib/Hamlib/blob/d269f30b754c1b38ad7a5360c32f20d7eafebc9d/rigs/yaesu/ftx1/ftx1_mem.c):
  independently documents the rejected `VM011` setter and `MC`-based entry into
  Memory mode. Only that bounded workaround informed this implementation;
  other upstream firmware observations do not replace this tool's own tests.

This implementation does not bundle Yaesu software, drivers, manual text, or
third-party application source. No Windows binary reverse engineering was needed
for this limited scope. Download proprietary material from its publisher.
