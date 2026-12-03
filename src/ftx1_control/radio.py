"""Memory workflows: query-only snapshots and opt-in selection/writes."""

import json
import os
import re
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .model import (
    CTCSS,
    DCS,
    MODES,
    SHIFTS,
    SQL_MR,
    FTXError,
    Memory,
    dump_csv,
    parse_mr,
)
from .transport import CAT


def sync_directory(path: Path) -> None:
    directory = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def save_new(path: Path, text: str) -> None:
    """Exclusive creation, flushed before any dependent radio mutation."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    sync_directory(path.parent)


def snapshot(cat: CAT, channels: list[int]) -> list[dict[str, str]]:
    result = []
    for channel in channels:
        ch = f"{channel:05}"
        mr = cat.query(f"MR{ch};")
        parse_mr(mr, channel)
        mt = cat.query(f"MT{ch};")
        if not re.fullmatch(rf"MT{ch}[\x20-\x3a\x3c-\x7e]{{12}};", mt):
            raise FTXError(f"Malformed/mismatched memory tag: {mt!r}")
        mz = cat.query(f"MZ{ch};")
        if not re.fullmatch(rf"MZ{ch}[01][0-9]{{9}};", mz):
            raise FTXError(f"Malformed/mismatched split record: {mz!r}")
        result.append({"mr": mr, "mt": mt, "mz": mz})
    return result


@contextmanager
def memory_selection(cat: CAT):
    if cat.query("VM0;") != "VM011;":
        raise FTXError("Select an ordinary MAIN memory on the front panel first (not VFO/MT)")
    original = cat.query("MC0;")
    if not re.fullmatch(r"MC0[0-9]{5};", original) or not 1 <= int(original[3:8]) <= 999:
        raise FTXError(f"Invalid original main memory: {original!r}")

    def restore() -> None:
        if not cat.synchronized:
            raise FTXError(
                "Session stopped; selection not restored. Inspect radio manually; no auto-retry."
            )
        select_memory(cat, int(original[3:8]))
        if cat.query("MC0;") != original or cat.query("VM0;") != "VM011;":
            raise FTXError("Could not verify restoration of original main memory")

    try:
        yield
    except BaseException as exc:
        try:
            restore()
        except (FTXError, OSError) as restoration_error:
            exc.add_note(f"Selection restoration failed: {restoration_error}")
        raise
    else:
        restore()


def set_main_mode(cat: CAT, mode: str) -> None:
    if mode not in ("00", "11"):
        raise FTXError(f"Unsupported MAIN mode transition: {mode!r}")
    if mode == "11":
        current = cat.query("MC0;")
        if not re.fullmatch(r"MC0[0-9]{5};", current) or not 1 <= int(current[3:8]) <= 999:
            raise FTXError(f"Cannot return to an ordinary memory: {current!r}")
        select_memory(cat, int(current[3:8]))
        return
    expected = f"VM0{mode};"
    if cat.query("VM0;") != expected:
        cat.set(expected)
        if cat.query("VM0;") != expected:
            raise FTXError("MAIN mode transition did not take effect; aborting")


def select_memory(cat: CAT, channel: int) -> None:
    expected = f"MC0{channel:05};"
    current_mode = cat.query("VM0;")
    current_channel = cat.query("MC0;")
    # MC enters Memory mode; VM011 is rejected by observed MAIN firmware 01-10.
    if current_channel != expected or current_mode != "VM011;":
        cat.set(expected)
    if cat.query("MC0;") != f"MC0{channel:05};" or cat.query("VM0;") != "VM011;":
        raise FTXError(f"Radio did not select memory {channel}; stopping before tone access")


def read_tones(cat: CAT, channel: int) -> tuple[str, str]:
    select_memory(cat, channel)
    return tone_registers(cat)


def tone_registers(cat: CAT) -> tuple[str, str]:
    values = []
    for kind, table in enumerate((CTCSS, DCS)):
        answer = cat.query(f"CN0{kind};")
        if not re.fullmatch(rf"CN0{kind}[0-9]{{3}};", answer):
            raise FTXError(f"Invalid tone response: {answer!r}")
        code = int(answer[4:7])
        if code >= len(table):
            raise FTXError(f"Tone index out of range: {code}")
        values.append(f"{table[code]:.1f}" if kind == 0 else f"{table[code]:03}")
    return values[0], values[1]


def export_memories(cat: CAT, records: list[dict[str, str]]) -> list[Memory]:
    memories = []
    with memory_selection(cat):
        for record in records:
            channel = int(record["mr"][2:7])
            fields = parse_mr(record["mr"], channel)
            tone, dcs = read_tones(cat, channel)
            if fields["channel_type"] != "1":
                raise FTXError(f"Channel {channel} is not an ordinary occupied memory")
            try:
                row = {
                    "channel": str(channel),
                    "frequency_hz": fields["frequency_hz"],
                    "name": record["mt"][7:19].rstrip(" "),
                    "mode": next(k for k, v in MODES.items() if v == fields["mode_code"]),
                    "shift": next(k for k, v in SHIFTS.items() if v == fields["shift_code"]),
                    "tone_mode": next(k for k, v in SQL_MR.items() if v == fields["sql_code"]),
                    "ctcss_hz": tone,
                    "dcs_code": dcs,
                    "tx_frequency_hz": record["mz"][8:17] if record["mz"][7] == "1" else "",
                    "clarifier_hz": fields["clarifier_hz"],
                    "rx_clarifier": fields["rx_clarifier"],
                    "tx_clarifier": fields["tx_clarifier"],
                }
            except StopIteration as exc:
                raise FTXError(f"Channel {channel} uses an unsupported mode/tone") from exc
            memories.append(Memory.from_row(row))
    return memories


def verify(cat: CAT, memory: Memory) -> None:
    record = snapshot(cat, [memory.channel])[0]
    if record["mr"] != memory.mr():
        raise FTXError(f"Memory {memory.channel}: MR read-back differs from requested data")
    if record["mt"][7:19].rstrip(" ") != memory.name:
        raise FTXError(f"Memory {memory.channel}: tag read-back mismatch")
    mz = record["mz"]
    if (mz[7] == "1") != (memory.tx_frequency_hz is not None):
        raise FTXError(f"Memory {memory.channel}: split enabled read-back mismatch")
    if memory.tx_frequency_hz is not None and int(mz[8:17]) != memory.tx_frequency_hz:
        raise FTXError(f"Memory {memory.channel}: split frequency read-back mismatch")
    if read_tones(cat, memory.channel) != (memory.ctcss_hz, memory.dcs_code):
        raise FTXError(f"Memory {memory.channel}: tone read-back mismatch")


def verify_staged(cat: CAT, memory: Memory) -> None:
    if cat.query("MC0;") != f"MC0{memory.channel:05};" or cat.query("VM0;") != "VM000;":
        raise FTXError("Wrong target or mode before AM; aborting")
    actual = parse_mr(cat.query("MR00000;"), 0)
    expected = parse_mr(memory.mr(), memory.channel)
    for key in expected.keys() - {"channel", "channel_type"}:
        if actual[key] != expected[key]:
            raise FTXError(f"VFO {key} did not take effect; aborting before AM")
    if actual["channel_type"] != "0":
        raise FTXError("MAIN is not reporting VFO state; aborting before AM")
    if tone_registers(cat) != (memory.ctcss_hz, memory.dcs_code):
        raise FTXError("VFO tones did not take effect; aborting before AM")


def apply(cat: CAT, memories: list[Memory], backup_dir: Path) -> Path:
    backup_dir.mkdir(mode=0o700, exist_ok=True)
    sync_directory(backup_dir.parent)
    run = backup_dir / datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    run.mkdir(mode=0o700)
    sync_directory(backup_dir)
    save_new(
        run / "plan.json",
        json.dumps([{"channel": m.channel, "commands": m.commands()} for m in memories], indent=2)
        + "\n",
    )
    journal_path = run / "journal.jsonl"
    save_new(journal_path, "")
    with journal_path.open("a", encoding="utf-8") as journal:

        def event(status: str, **details) -> None:
            journal.write(json.dumps({"status": status, **details}) + "\n")
            journal.flush()
            os.fsync(journal.fileno())

        event("started", warning="Not a full radio backup; external microSD backup required")
        try:
            records = snapshot(cat, [m.channel for m in memories])
            save_new(run / "before-query-only.json", json.dumps(records, indent=2) + "\n")
            before = export_memories(cat, records)
            save_new(run / "before.csv", dump_csv(before))
            event("backup-durable")
            with memory_selection(cat):
                # Check that mode transitions work before MW can overwrite a slot.
                select_memory(cat, memories[0].channel)
                set_main_mode(cat, "00")
                set_main_mode(cat, "11")
                event("mode-preflight-verified")
                for memory in memories:
                    event("write-intent", channel=memory.channel)
                    for command in memory.commands():
                        if command == "AM;":
                            verify_staged(cat, memory)
                        if command == "VM000;":
                            set_main_mode(cat, command[3:5])
                        elif command.startswith("MC0"):
                            select_memory(cat, memory.channel)
                        else:
                            cat.set(command)
                        if command.startswith("MC0") and cat.query("MC0;") != command:
                            raise FTXError("Memory selection did not take effect; aborting")
                        if command == "VM000;" and cat.query("VM0;") != command:
                            raise FTXError("VFO mode did not take effect; aborting")
                    verify(cat, memory)
                    event("verified", channel=memory.channel)
            after = snapshot(cat, [m.channel for m in memories])
            save_new(run / "after-query-only.json", json.dumps(after, indent=2) + "\n")
            event("complete")
        except BaseException as exc:
            exc.add_note(f"Recovery files: {run}")
            event("failed", error=str(exc), recovery="No rollback/retry; inspect radio and backups")
            raise
    return run
