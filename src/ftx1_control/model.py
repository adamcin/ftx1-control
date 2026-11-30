"""CSV schema and CAT memory record codecs. No device I/O."""

import csv
import io
import re
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


class FTXError(Exception):
    """An operation that must stop rather than guess."""


MODES = dict(
    zip(
        (
            "LSB",
            "USB",
            "CW-U",
            "FM",
            "AM",
            "RTTY-L",
            "CW-L",
            "DATA-L",
            "RTTY-U",
            "DATA-FM",
            "FM-N",
            "DATA-U",
            "AM-N",
            "PSK",
            "DATA-FM-N",
            "C4FM-DN",
            "C4FM-VW",
        ),
        "123456789ABCDEFHI",
        strict=True,
    )
)
SHIFTS = {"simplex": "0", "plus": "1", "minus": "2"}
SQL_MR = {"off": "0", "tsql": "1", "tone": "2", "dcs": "3"}
SQL_CT = {"off": "0", "tone": "1", "tsql": "2", "dcs": "3"}
CTCSS = tuple(
    Decimal(s)
    for s in (
        "67.0 69.3 71.9 74.4 77.0 79.7 82.5 85.4 88.5 91.5 94.8 97.4 100.0 103.5 "
        "107.2 110.9 114.8 118.8 123.0 127.3 131.8 136.5 141.3 146.2 151.4 156.7 "
        "159.8 162.2 165.5 167.9 171.3 173.8 177.3 179.9 183.5 186.2 189.9 192.8 "
        "196.6 199.5 203.5 206.5 210.7 218.1 225.7 229.1 233.6 241.8 250.3 254.1"
    ).split()
)
DCS = tuple(
    int(s)
    for s in (
        "023 025 026 031 032 036 043 047 051 053 054 065 071 072 073 074 114 115 "
        "116 122 125 131 132 134 143 145 152 155 156 162 165 172 174 205 212 223 "
        "225 226 243 244 245 246 251 252 255 261 263 265 266 271 274 306 311 315 "
        "325 331 332 343 346 351 356 364 365 371 411 412 413 423 431 432 445 446 "
        "452 454 455 462 464 465 466 503 506 516 523 526 532 546 565 606 612 624 "
        "627 631 632 654 662 664 703 712 723 731 732 734 743 754"
    ).split()
)


def channel_number(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,5}", text) or not 1 <= int(text) <= 999:
        raise FTXError(f"Invalid ordinary memory channel: {text!r}; expected 1..999")
    return int(text)


def frequency(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", text):
        raise FTXError(f"Expected whole Hz, not MHz: {text!r}")
    value = int(text)
    if not (30_000 <= value < 174_000_000 or 400_000_000 <= value < 470_000_000):
        raise FTXError(f"Frequency outside stock receiver coverage: {value}")
    return value


@dataclass(frozen=True)
class Memory:
    channel: int
    frequency_hz: int
    name: str
    mode: str
    shift: str
    tone_mode: str
    ctcss_hz: str
    dcs_code: str
    tx_frequency_hz: int | None
    clarifier_hz: int
    rx_clarifier: int
    tx_clarifier: int

    @classmethod
    def from_row(cls, row: dict[str, str]) -> "Memory":
        try:
            ch = channel_number(row["channel"])
            freq = frequency(row["frequency_hz"])
            name = row["name"].rstrip(" ")
            if len(name) > 12 or any(not 32 <= ord(c) <= 126 or c == ";" for c in name):
                raise FTXError("Name must be <=12 printable ASCII characters without semicolons")
            mode = row["mode"]
            shift = row["shift"]
            sql = row["tone_mode"]
            if mode not in MODES or shift not in SHIFTS or sql not in SQL_MR:
                raise FTXError("Unknown mode, shift, or tone_mode")
            tone = Decimal(row["ctcss_hz"])
            if tone not in CTCSS:
                raise FTXError(f"Unsupported CTCSS tone: {row['ctcss_hz']!r}")
            if not re.fullmatch(r"[0-9]{1,3}", row["dcs_code"]):
                raise FTXError("DCS code must be a decimal code from the radio's table")
            dcs = int(row["dcs_code"])
            if dcs not in DCS:
                raise FTXError(f"Unsupported DCS code: {dcs}")
            tx = frequency(row["tx_frequency_hz"]) if row["tx_frequency_hz"] else None
            clarifier = row["clarifier_hz"]
            if not re.fullmatch(r"[+-]?[0-9]{1,4}", clarifier):
                raise FTXError("clarifier_hz must be an integer in -9990..9990")
            clar = int(clarifier)
            if abs(clar) > 9990:
                raise FTXError("clarifier_hz outside -9990..9990")
            if row["rx_clarifier"] not in ("0", "1") or row["tx_clarifier"] not in ("0", "1"):
                raise FTXError("Clarifier enable fields must be 0 or 1")
            if mode not in ("FM", "FM-N") and (shift != "simplex" or sql != "off"):
                raise FTXError("This version supports shifts and tones only in FM/FM-N")
            if tx is not None and shift != "simplex":
                raise FTXError("Use simplex shift with an explicit split TX frequency")
            return cls(
                ch,
                freq,
                name,
                mode,
                shift,
                sql,
                f"{tone:.1f}",
                f"{dcs:03}",
                tx,
                clar,
                int(row["rx_clarifier"]),
                int(row["tx_clarifier"]),
            )
        except (KeyError, ValueError, InvalidOperation) as exc:
            raise FTXError(f"Invalid CSV field: {exc}") from exc

    def row(self) -> dict[str, str]:
        return {key: "" if value is None else str(value) for key, value in asdict(self).items()}

    def mr(self) -> str:
        return (
            f"MR{self.channel:05}{self.frequency_hz:09}{self.clarifier_hz:+05}"
            f"{self.rx_clarifier}{self.tx_clarifier}{MODES[self.mode]}1"
            f"{SQL_MR[self.tone_mode]}00{SHIFTS[self.shift]};"
        )

    def commands(self) -> list[str]:
        ch = f"{self.channel:05}"
        # MW creates/initializes the record; AM is needed to persist tone registers.
        return [
            "MW" + self.mr()[2:],
            "VM011;",
            f"MC0{ch};",
            "VM000;",
            "MD04;",
            f"OS0{SHIFTS[self.shift]};",
            f"MD0{MODES[self.mode]};",
            f"FA{self.frequency_hz:09};",
            f"CF001{self.clarifier_hz:+05};",
            f"CF000{self.rx_clarifier}{self.tx_clarifier}000;",
            f"CT0{SQL_CT[self.tone_mode]};",
            f"CN00{CTCSS.index(Decimal(self.ctcss_hz)):03};",
            f"CN01{DCS.index(int(self.dcs_code)):03};",
            "AM;",
            f"MT{ch}{self.name:<12};",
            f"MZ{ch}{int(self.tx_frequency_hz is not None)}"
            f"{(self.tx_frequency_hz or self.frequency_hz):09};",
        ]


FIELDS = tuple(Memory.__dataclass_fields__)
MR_PATTERN = re.compile(
    r"MR([0-9]{5})([0-9]{9})([+-][0-9]{4})([01])([01])"
    r"([0123456789ABCDEFHI])([01235])([0-5])00([012]);"
)


def parse_mr(frame: str, channel: int) -> dict[str, str]:
    match = MR_PATTERN.fullmatch(frame)
    if not match or int(match[1]) != channel:
        raise FTXError(f"Invalid or mismatched MR response for {channel}: {frame!r}")
    keys = (
        "channel",
        "frequency_hz",
        "clarifier_hz",
        "rx_clarifier",
        "tx_clarifier",
        "mode_code",
        "channel_type",
        "sql_code",
        "shift_code",
    )
    return dict(zip(keys, match.groups(), strict=True))


def load_csv(path: Path) -> list[Memory]:
    with path.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file, strict=True)
        if reader.fieldnames is None or tuple(reader.fieldnames) != FIELDS:
            raise FTXError(f"Expected CSV header: {','.join(FIELDS)}")
        result = []
        seen = set()
        for row in reader:
            if None in row or any(v is None for v in row.values()):
                raise FTXError(f"CSV line {reader.line_num}: wrong number of columns")
            try:
                item = Memory.from_row(row)
            except FTXError as exc:
                raise FTXError(f"CSV line {reader.line_num}: {exc}") from exc
            if item.channel in seen:
                raise FTXError(f"Duplicate channel: {item.channel}")
            seen.add(item.channel)
            result.append(item)
        if not result:
            raise FTXError("CSV contains no memory channels")
        return result


def dump_csv(memories: list[Memory]) -> str:
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=FIELDS)
    writer.writeheader()
    writer.writerows(memory.row() for memory in memories)
    return output.getvalue()
