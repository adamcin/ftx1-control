import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from ftx1_control.cli import main
from ftx1_control.model import (
    CTCSS,
    DCS,
    MODES,
    SHIFTS,
    SQL_CT,
    SQL_MR,
    FTXError,
    Memory,
    dump_csv,
    load_csv,
    parse_mr,
)
from ftx1_control.radio import apply, export_memories, save_new, snapshot
from ftx1_control.transport import CAT

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "memories.csv"


class ScriptPort:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.buffer = bytearray()
        self.sent = []

    @property
    def in_waiting(self):
        return len(self.buffer)

    def write(self, data):
        self.sent.append(data.decode())
        self.buffer.extend(next(self.replies, b""))
        return len(data)

    def flush(self):
        pass

    def read(self, size):
        if not self.buffer:
            time.sleep(0.0001)
            return b""
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result


class RadioPort(ScriptPort):
    """Simulated external CAT boundary, including silent setters and MW tone loss."""

    def __init__(self, memories):
        super().__init__([])
        self.slots = {m.channel: m for m in memories}
        self.selected = memories[0].channel
        self.mode = "11"
        self.draft = memories[0]
        self.inhibited = True
        self.fail_command = None
        self.drop_name = False
        self.am_hook = None
        self.ignore_command = None

    def write(self, data):
        command = data.decode()
        self.sent.append(command)
        response = self.respond(command)
        self.buffer.extend(response.encode())
        return len(data)

    def respond(self, command):
        if command == self.fail_command:
            return "?;"
        if command == self.ignore_command:
            return ""
        if command == "ID;":
            return "ID0840;"
        if command == "AI;":
            return "AI0;"
        if command == "RI0;":
            return "RI00000000;"
        if command == "EX030512;":
            return f"EX030512{int(self.inhibited)};"
        if command == "VM0;":
            return f"VM0{self.mode};"
        if command == "MC0;":
            return f"MC0{self.selected:05};"
        if command == "MR00000;":
            return "MR00000" + self.draft.mr()[7:24] + "0" + self.draft.mr()[25:]
        if command.startswith(("MR", "MT", "MZ")) and len(command) == 8:
            ch = int(command[2:7])
            if ch not in self.slots:
                return "?;"
            memory = self.slots[ch]
            if command.startswith("MR"):
                return memory.mr()
            if command.startswith("MT"):
                return f"MT{ch:05}{memory.name:<12};"
            return (
                f"MZ{ch:05}{int(memory.tx_frequency_hz is not None)}"
                f"{(memory.tx_frequency_hz or memory.frequency_hz):09};"
            )
        if command in ("CN00;", "CN01;"):
            memory = self.slots[self.selected] if self.mode == "11" else self.draft
            kind = command[3]
            code = (
                CTCSS.index(Decimal(memory.ctcss_hz))
                if kind == "0"
                else DCS.index(int(memory.dcs_code))
            )
            return f"CN0{kind}{code:03};"
        if command.startswith("MW"):
            ch = int(command[2:7])
            current = self.slots[ch]
            fields = parse_mr("MR" + command[2:], ch)
            self.slots[ch] = replace(
                current,
                frequency_hz=int(fields["frequency_hz"]),
                mode=next(k for k, v in MODES.items() if v == fields["mode_code"]),
                shift=next(k for k, v in SHIFTS.items() if v == fields["shift_code"]),
                tone_mode=next(k for k, v in SQL_MR.items() if v == fields["sql_code"]),
                ctcss_hz="100.0",
                dcs_code="023",
                clarifier_hz=int(fields["clarifier_hz"]),
                rx_clarifier=int(fields["rx_clarifier"]),
                tx_clarifier=int(fields["tx_clarifier"]),
            )
        elif command.startswith("VM0"):
            self.mode = command[3:5]
            if self.mode == "00":
                self.draft = self.slots[self.selected]
        elif command.startswith("MC0"):
            ch = int(command[3:8])
            if ch in self.slots:
                self.selected = ch
                self.mode = "11"
        elif command.startswith("MD0"):
            self.draft = replace(
                self.draft, mode=next(k for k, v in MODES.items() if v == command[3])
            )
        elif command.startswith("OS0"):
            self.draft = replace(
                self.draft, shift=next(k for k, v in SHIFTS.items() if v == command[3])
            )
        elif command.startswith("FA"):
            self.draft = replace(self.draft, frequency_hz=int(command[2:-1]))
        elif command.startswith("CF001"):
            self.draft = replace(self.draft, clarifier_hz=int(command[5:-1]))
        elif command.startswith("CF000"):
            self.draft = replace(
                self.draft, rx_clarifier=int(command[5]), tx_clarifier=int(command[6])
            )
        elif command.startswith("CT0"):
            self.draft = replace(
                self.draft, tone_mode=next(k for k, v in SQL_CT.items() if v == command[3])
            )
        elif command.startswith("CN0"):
            code = int(command[4:7])
            self.draft = replace(
                self.draft,
                **(
                    {"ctcss_hz": f"{CTCSS[code]:.1f}"}
                    if command[3] == "0"
                    else {"dcs_code": f"{DCS[code]:03}"}
                ),
            )
        elif command == "AM;":
            if self.am_hook:
                self.am_hook()
            self.slots[self.selected] = replace(self.draft, channel=self.selected)
        elif command.startswith("MT"):
            ch = int(command[2:7])
            if not self.drop_name:
                self.slots[ch] = replace(self.slots[ch], name=command[7:19].rstrip())
        elif command.startswith("MZ"):
            ch = int(command[2:7])
            self.slots[ch] = replace(
                self.slots[ch],
                tx_frequency_hz=int(command[8:17]) if command[7] == "1" else None,
            )
        else:
            raise AssertionError(f"Unimplemented simulated command: {command}")
        return ""


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.memories = load_csv(EXAMPLE)

    def test_csv_roundtrip_and_spreadsheet_numbers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.csv"
            path.write_text(dump_csv(self.memories).replace("100.0", "100"))
            self.assertEqual(self.memories, load_csv(path))

    def test_invalid_csv_stops_before_serial_access(self):
        invalid = (
            {"name": "HI;MX1;"},
            {"frequency_hz": "146.52"},
            {"frequency_hz": "200000000"},
            {"channel": "0"},
            {"ctcss_hz": "NaN"},
            {"dcs_code": "999"},
            {"clarifier_hz": "9999"},
            {"tx_frequency_hz": "146000000", "shift": "minus"},
        )
        for change in invalid:
            with self.subTest(change=change):
                with self.assertRaises(FTXError):
                    Memory.from_row(self.memories[0].row() | change)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duplicates.csv"
            path.write_text(dump_csv([self.memories[0], self.memories[0]]))
            with self.assertRaisesRegex(FTXError, "Duplicate"):
                load_csv(path)

    def test_dcs_526_and_ctcss_encoding_are_not_upstream_typos(self):
        memory = replace(self.memories[0], tone_mode="tone", ctcss_hz="159.8", dcs_code="526")
        self.assertIn("CN00026;", memory.commands())
        self.assertIn("CN01083;", memory.commands())
        self.assertIn("CT01;", memory.commands())
        self.assertEqual(memory.mr()[25], "2")

    def test_literal_memory_frame_and_reserved_fields(self):
        frame = "MR00002145250000+000000412002;"
        self.assertEqual(self.memories[1].mr(), frame)
        self.assertEqual(parse_mr(frame, 2)["frequency_hz"], "145250000")
        for invalid in (frame.replace("002;", "012;"), frame.replace("00002", "00001", 1)):
            with self.assertRaises(FTXError):
                parse_mr(invalid, 2)


class TransportTests(unittest.TestCase):
    def test_query_capability_cannot_transmit_or_set(self):
        port = ScriptPort([])
        cat = CAT(port)
        for command in (
            "MX1;",
            "TX1;",
            "FA146520000;",
            "MC000001;",
            "ID;MX1;",
            "EX0305120;",
            "EX0305121;",
            "EX030511;",
        ):
            with self.subTest(command=command), self.assertRaises(FTXError):
                cat.query(command)
        with self.assertRaises(FTXError):
            cat.set("AM;")
        self.assertEqual(port.sent, [])

    def test_silent_sets_and_fragmented_queries(self):
        port = ScriptPort([b"ID0840;", b"RI00000000;", b"EX0305121;", b""])
        cat = CAT(port, mutable=True, timeout=0.003)
        self.assertEqual(cat.query("ID;"), "ID0840;")
        cat.set("MC000001;")
        self.assertEqual(port.sent, ["ID;", "RI0;", "EX030512;", "MC000001;"])

    def test_rejected_memory_mode_setter_is_not_available(self):
        port = ScriptPort([])
        with self.assertRaisesRegex(FTXError, "denied"):
            CAT(port, mutable=True).set("VM011;")
        self.assertEqual(port.sent, [])

    def test_timeouts_rejections_truncation_and_wrong_prefix_stop_session(self):
        for response in (b"", b"?;", b"ID08", b"FA146520000;", b"ID" + b"0" * 256):
            with self.subTest(response=response):
                port = ScriptPort([response])
                cat = CAT(port, timeout=0.003)
                with self.assertRaises(FTXError):
                    cat.query("ID;")
                with self.assertRaisesRegex(FTXError, "desynchronized"):
                    cat.query("ID;")
                self.assertEqual(port.sent, ["ID;"])

    def test_wrong_radio_and_uninhibited_radio_are_rejected(self):
        for responses in (
            [b"ID0362;"],
            [b"ID0840;", b"RI00000000;", b"EX0305120;"],
            [b"ID0840;", b"RI00020000;", b"EX0305120;"],
        ):
            with self.subTest(responses=responses):
                with self.assertRaises(FTXError):
                    CAT(ScriptPort(responses), timeout=0.003).identify()

    def test_idle_receive_with_inhibit_enabled_is_accepted(self):
        port = ScriptPort([b"ID0840;", b"RI00000000;", b"EX0305121;", b"AI0;"])
        CAT(port, timeout=0.003).identify()
        self.assertEqual(port.sent, ["ID;", "RI0;", "EX030512;", "AI;"])

    def test_unsafe_activity_or_bad_menu_answer_never_sends_setter(self):
        for replies in (
            [b"RI00010000;"],
            [b"RI00100000;"],
            [b"RI00000100;"],
            [b"RI00000010;"],
            [b"RI00000000;", b"EX0305122;"],
            [b"RI00000000;", b"EX0305111;"],
        ):
            port = ScriptPort(replies)
            with self.subTest(replies=replies), self.assertRaises(FTXError):
                CAT(port, mutable=True, timeout=0.003).set("VM000;")
            self.assertNotIn("VM000;", port.sent)

    def test_control_lines_are_preconfigured_before_open(self):
        from ftx1_control.transport import serial_cat

        radio = RadioPort(load_csv(EXAMPLE))
        radio.close = lambda: None

        def opened():
            self.assertFalse(radio.dtr)
            self.assertFalse(radio.rts)
            self.assertEqual(radio.port, "/dev/cu.fake-cat1")

        radio.open = opened
        with patch("serial.Serial", return_value=radio) as constructor:
            with serial_cat("/dev/cu.fake-cat1", 38400, 1):
                pass
        self.assertIsNone(constructor.call_args.kwargs["port"])
        self.assertFalse(constructor.call_args.kwargs["rtscts"])
        self.assertTrue(constructor.call_args.kwargs["exclusive"])

    def test_interruption_during_reply_desynchronizes_session(self):
        port = ScriptPort([])
        cat = CAT(port, mutable=True, timeout=0.003)
        with patch.object(port, "read", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                cat.query("RI0;")
        self.assertFalse(cat.synchronized)
        with self.assertRaisesRegex(FTXError, "desynchronized"):
            cat.set("VM000;")


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.memories = load_csv(EXAMPLE)
        self.port = RadioPort(self.memories)
        self.cat = CAT(self.port, mutable=True, timeout=0.001)
        self.cat.identify()

    def test_query_only_snapshot_does_not_select_memory(self):
        self.cat.mutable = False
        records = snapshot(self.cat, [1, 3])
        self.assertEqual(len(records), 2)
        self.assertFalse(any(c.startswith(("VM", "MC", "CN")) for c in self.port.sent))
        with self.assertRaisesRegex(FTXError, "ambiguous"):
            snapshot(self.cat, [4])

    def test_tone_export_restores_original_selection(self):
        self.port.selected = 3
        records = snapshot(self.cat, [1, 2])
        exported = export_memories(self.cat, records)
        self.assertEqual(exported, self.memories[:2])
        self.assertEqual(self.port.selected, 3)
        self.assertEqual(self.port.mode, "11")

    def test_current_memory_export_does_not_send_redundant_setters(self):
        self.port.fail_command = "VM011;"
        records = snapshot(self.cat, [1])
        self.assertEqual(export_memories(self.cat, records), [self.memories[0]])
        self.assertNotIn("VM011;", self.port.sent)
        self.assertNotIn("MC000001;", self.port.sent)

    def test_return_to_memory_uses_mc_not_rejected_vm_setter(self):
        from ftx1_control.radio import set_main_mode

        self.port.fail_command = "VM011;"
        set_main_mode(self.cat, "00")
        self.assertEqual(self.port.mode, "00")
        set_main_mode(self.cat, "11")
        self.assertEqual(self.port.mode, "11")
        self.assertIn("MC000001;", self.port.sent)
        self.assertNotIn("VM011;", self.port.sent)

    def test_rejected_mode_preflight_stops_before_memory_write(self):
        for rejected in ("VM000;", "MC000001;"):
            port = RadioPort(self.memories)
            port.fail_command = rejected
            cat = CAT(port, mutable=True, timeout=0.001)
            with self.subTest(rejected=rejected), tempfile.TemporaryDirectory() as directory:
                with self.assertRaisesRegex(FTXError, "rejected|Unexpected response"):
                    apply(cat, [self.memories[0]], Path(directory))
                run = next(Path(directory).iterdir())
                self.assertTrue((run / "before.csv").is_file())
                self.assertNotIn('"status": "write-intent"', (run / "journal.jsonl").read_text())
            self.assertFalse(any(command.startswith("MW") for command in port.sent))

    def test_apply_backs_up_before_writing_and_verifies_real_boundary(self):
        changed = replace(
            self.memories[1],
            frequency_hz=145300000,
            name="NEW",
            ctcss_hz="159.8",
            dcs_code="526",
            clarifier_hz=-120,
            rx_clarifier=1,
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def at_commit():
                run = next(root.iterdir())
                self.assertEqual(load_csv(run / "before.csv"), [self.memories[1]])
                self.assertIn("write-intent", (run / "journal.jsonl").read_text())

            self.port.am_hook = at_commit
            run = apply(self.cat, [changed], root)
            self.assertEqual(self.port.slots[2], changed)
            self.assertEqual(self.port.slots[1], self.memories[0])
            self.assertEqual(self.port.slots[3], self.memories[2])
            events = [json.loads(line) for line in (run / "journal.jsonl").read_text().splitlines()]
            self.assertEqual(events[-1]["status"], "complete")
            self.assertEqual(self.port.selected, 1)
            self.assertEqual(os.stat(run / "before.csv").st_mode & 0o777, 0o600)

    def test_apply_stops_on_readback_mismatch_and_retains_recovery_files(self):
        self.port.drop_name = True
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(FTXError, "tag read-back"):
                apply(self.cat, [replace(self.memories[0], name="CHANGED")], Path(directory))
            run = next(Path(directory).iterdir())
            self.assertTrue((run / "before.csv").is_file())
            self.assertIn('"status": "failed"', (run / "journal.jsonl").read_text())
            self.assertNotIn('"status": "complete"', (run / "journal.jsonl").read_text())

    def test_unoccupied_target_and_failed_backup_never_write(self):
        for failure, changes in (
            ("MR00002;", [self.memories[1]]),
            (None, [replace(self.memories[0], channel=4)]),
        ):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                port = RadioPort(self.memories)
                port.fail_command = failure
                cat = CAT(port, mutable=True, timeout=0.001)
                with self.assertRaises(FTXError):
                    apply(cat, changes, Path(directory))
                self.assertFalse(any(c.startswith("MW") for c in port.sent))

    def test_tx_inhibit_is_rechecked_before_every_mutation(self):
        self.port.inhibited = False
        with self.assertRaisesRegex(FTXError, "INHIBIT"):
            self.cat.set("VM000;")
        self.assertNotIn("VM000;", self.port.sent)

    def test_ignored_mode_or_staged_setting_stops_before_am(self):
        for ignored in ("VM000;", "CN00026;"):
            port = RadioPort(self.memories)
            port.ignore_command = ignored
            cat = CAT(port, mutable=True, timeout=0.001)
            change = replace(self.memories[1], frequency_hz=145300000, ctcss_hz="159.8")
            with self.subTest(ignored=ignored), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(FTXError):
                    apply(cat, [change], Path(directory))
                self.assertNotIn("AM;", port.sent)

    def test_multiple_memories_split_and_dcs_roundtrip(self):
        changes = [
            replace(self.memories[0], mode="USB", frequency_hz=14250000),
            replace(self.memories[1], tone_mode="tsql", ctcss_hz="123.0"),
            replace(
                self.memories[2],
                mode="FM-N",
                tone_mode="dcs",
                dcs_code="526",
                tx_frequency_hz=438500000,
            ),
        ]
        with tempfile.TemporaryDirectory() as directory:
            apply(self.cat, changes, Path(directory))
        self.assertEqual(list(self.port.slots.values()), changes)

    def test_existing_files_are_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "backup"
            save_new(path, "original")
            with self.assertRaises(FileExistsError):
                save_new(path, "replacement")
            self.assertEqual(path.read_text(), "original")


class CLITests(unittest.TestCase):
    def test_offline_commands_never_open_serial(self):
        for action in ("validate", "plan"):
            with self.subTest(action=action), patch("sys.argv", ["ftx1", action, str(EXAMPLE)]):
                with patch("serial.Serial", side_effect=AssertionError("device opened")):
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(main(), 0)

    def test_apply_missing_any_acknowledgement_never_opens_serial(self):
        required = [
            ["--ack-serial-risk"],
            ["--allow-selection"],
            ["--ack-microsd-backup"],
            ["--experimental-write"],
            ["--confirm", "WRITE"],
        ]
        for missing in range(len(required)):
            flags = [v for i, group in enumerate(required) if i != missing for v in group]
            argv = [
                "ftx1",
                "apply",
                str(EXAMPLE),
                "--port",
                "/dev/cu.fake",
                "--backup-dir",
                "/unused",
                *flags,
            ]
            with self.subTest(missing=missing), patch("sys.argv", argv):
                with patch("serial.Serial", side_effect=AssertionError("device opened")):
                    with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        main()


if __name__ == "__main__":
    unittest.main()
