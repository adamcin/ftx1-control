import argparse
import csv
import json
import sys
from pathlib import Path

from .model import FTXError, channel_number, dump_csv, load_csv
from .radio import apply, export_memories, save_new, snapshot
from .transport import serial_cat


def channels(text: str) -> list[int]:
    try:
        result = []
        for part in text.split(","):
            if "-" in part:
                start, end = part.split("-", 1)
                low, high = channel_number(start), channel_number(end)
                if low > high:
                    raise FTXError("Descending channel range")
                result.extend(range(low, high + 1))
            else:
                result.append(channel_number(part))
        if len(set(result)) != len(result):
            raise FTXError("Overlapping/duplicate channels")
        return result
    except FTXError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        description="Experimental FTX-1 memory tools. No serial access without a live subcommand."
    )
    sub = root.add_subparsers(dest="action", required=True)
    sub.add_parser("ports", help="List serial devices WITHOUT opening them")
    for action in ("validate", "plan"):
        command = sub.add_parser(action, help="Offline; never opens a device")
        command.add_argument("csv", type=Path)
    for action in ("probe", "snapshot", "export", "apply"):
        command = sub.add_parser(action)
        command.add_argument("--port", required=True, help="Explicit /dev/cu.* Enhanced CAT-1 port")
        command.add_argument(
            "--baud", type=int, choices=(4800, 9600, 19200, 38400, 115200), default=38400
        )
        command.add_argument("--stopbits", type=int, choices=(1, 2), default=1)
        command.add_argument(
            "--ack-serial-risk",
            action="store_true",
            required=True,
            help="Confirm CAT-1, front-panel TX INHIBIT, RPTT/PC KEYING OFF, VOX OFF; "
            "opening USB serial can glitch DTR/RTS",
        )
        if action in ("snapshot", "export"):
            command.add_argument(
                "--channels",
                type=channels,
                required=True,
                help="Known occupied slots, e.g. 1,4-6; errors are not skipped",
            )
            command.add_argument("--output", type=Path, required=True)
        if action in ("export", "apply"):
            command.add_argument(
                "--allow-selection",
                action="store_true",
                required=True,
                help="May change main memory selection; MAIN must start in Memory",
            )
        if action == "apply":
            command.add_argument("csv", type=Path)
            command.add_argument("--backup-dir", type=Path, required=True)
            command.add_argument(
                "--ack-microsd-backup",
                action="store_true",
                required=True,
                help="Confirm you have a separate radio-native microSD backup",
            )
            command.add_argument(
                "--experimental-write",
                action="store_true",
                required=True,
                help="Acknowledge limited hardware validation; see README for tested coverage",
            )
            command.add_argument("--confirm", choices=("WRITE",), required=True)
    return root


def run(args: argparse.Namespace) -> None:
    if args.action == "ports":
        from serial.tools.list_ports import comports

        print(
            json.dumps(
                [
                    {"device": p.device, "description": p.description, "hwid": p.hwid}
                    for p in sorted(comports(), key=lambda p: p.device)
                ],
                indent=2,
            )
        )
        return
    memories = load_csv(args.csv) if hasattr(args, "csv") else None
    if args.action == "validate":
        print(f"Valid: {len(memories)} ordinary memory channels. No device opened.")
        return
    if args.action == "plan":
        print(
            json.dumps(
                {
                    "status": "OFFLINE PLAN ONLY - experimental; does not execute",
                    "scope": "Existing ordinary slots only; unlisted slots are not targeted",
                    "side_effects": "Changes MAIN VFO; attempts to restore memory selection",
                    "channels": [
                        {"channel": memory.channel, "commands": memory.commands()}
                        for memory in memories
                    ],
                },
                indent=2,
            )
        )
        return
    if hasattr(args, "output") and args.output.exists():
        raise FTXError(f"Refusing to overwrite {args.output}")
    with serial_cat(
        args.port, args.baud, args.stopbits, mutable=args.action in ("export", "apply")
    ) as cat:
        if args.action == "probe":
            print("FTX-1 identified (ID0840); TX INHIBIT confirmed. Queries only.")
        elif args.action in ("snapshot", "export"):
            records = snapshot(cat, args.channels)
            if args.action == "snapshot":
                text = (
                    json.dumps(
                        {
                            "format": "ftx1-query-snapshot-v1",
                            "warning": "Incomplete: omits stored tones, groups and menu settings",
                            "records": records,
                        },
                        indent=2,
                    )
                    + "\n"
                )
            else:
                text = dump_csv(export_memories(cat, records))
            save_new(args.output, text)
            print(f"Saved {args.output}")
        elif args.action == "apply":
            # argparse enforces the write acknowledgements before any device is opened.
            print(f"Backup/journal root: {args.backup_dir}", flush=True)
            run_dir = apply(cat, memories, args.backup_dir)
            print(f"Read-back verified {len(memories)} channels; backups/journal: {run_dir}")


def main() -> int:
    args = parser().parse_args()
    try:
        run(args)
    except (FTXError, OSError, csv.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        for note in getattr(exc, "__notes__", ()):
            print(note, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted; no automatic retry. Inspect radio and any journal.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
