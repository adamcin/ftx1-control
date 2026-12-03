"""Bounded CAT framing with separate query and mutation capabilities."""

import re
import time
from contextlib import contextmanager

from .model import FTXError

QUERIES = re.compile(
    r"(?:ID|RI0|EX030512|VE[0-3]|VM0|MC0|AI|MR[0-9]{5}|MT[0-9]{5}|MZ[0-9]{5}|CN0[01]);"
)
SETS = re.compile(
    r"(?:MW[0-9]{14}[+-][0-9]{4}[01]{2}[123456789ABCDEFHI]1[0-3]00[012]"
    r"|VM000|MC0[0-9]{5}|MD0[123456789ABCDEFHI]|OS0[012]"
    r"|FA[0-9]{9}|CF001[+-][0-9]{4}|CF000[01]{2}000|CT0[0-3]"
    r"|CN0[01][0-9]{3}|AM|MT[0-9]{5}[\x20-\x3a\x3c-\x7e]{12}"
    r"|MZ[0-9]{5}[01][0-9]{9});"
)


class CAT:
    def __init__(self, port, *, mutable: bool = False, timeout: float = 1.0):
        self.port = port
        self.mutable = mutable
        self.timeout = timeout
        self.synchronized = True

    def _frame(self, deadline: float) -> str | None:
        data = bytearray()
        while time.monotonic() < deadline:
            byte = self.port.read(1)
            if not byte:
                continue
            data.extend(byte)
            if len(data) > 256:
                raise FTXError("Oversized CAT response; stopping")
            if byte == b";":
                try:
                    return data.decode("ascii")
                except UnicodeDecodeError as exc:
                    raise FTXError("Non-ASCII CAT response") from exc
        if data:
            raise FTXError(f"Truncated CAT response: {bytes(data)!r}")
        return None

    def _send(self, command: str) -> None:
        if not self.synchronized:
            raise FTXError("CAT session is desynchronized; reconnect, do not retry writes")
        try:
            # Unsolicited/stale input cannot safely be attributed to this request.
            if self.port.in_waiting:
                raise FTXError("Unexpected pending CAT data; close other apps and disable AI")
            encoded = command.encode("ascii")
            if self.port.write(encoded) != len(encoded):
                raise FTXError("Partial CAT write; session stopped")
            self.port.flush()
        except (FTXError, OSError, KeyboardInterrupt):
            self.synchronized = False
            raise

    def query(self, command: str) -> str:
        if not QUERIES.fullmatch(command):
            raise FTXError(f"Not an allowed query: {command!r}")
        self._send(command)
        try:
            answer = self._frame(time.monotonic() + self.timeout)
            if answer is None:
                raise FTXError(f"Timed out waiting for {command!r}; not an empty channel")
            if answer == "?;":
                raise FTXError(
                    f"Radio rejected {command!r}; empty/unsupported is ambiguous, not skipped"
                )
            if not answer.startswith(command[:2]):
                raise FTXError(f"Unexpected reply to {command!r}: {answer!r}")
            return answer
        except (FTXError, OSError, KeyboardInterrupt):
            self.synchronized = False
            raise

    def require_inhibited(self) -> str:
        answer = self.query("RI0;")
        if not re.fullmatch(r"RI0[01][012][012]0[01][012][01];", answer):
            raise FTXError(f"Malformed radio status: {answer!r}")
        if answer[5] == "1" or answer[4] != "0" or answer[7:9] != "00":
            raise FTXError(
                f"Require no TX, recording/playback, tuner or scan activity; status: {answer!r}"
            )
        # RI reports operating status, not the configured TX INHIBIT menu flag.
        inhibit = self.query("EX030512;")
        if not re.fullmatch(r"EX030512[01];", inhibit):
            raise FTXError(f"Malformed TX INHIBIT menu response: {inhibit!r}")
        if inhibit != "EX0305121;":
            raise FTXError("Require TX INHIBIT ON; EX030512 reports it is OFF")
        return answer

    def identify(self) -> None:
        answer = self.query("ID;")
        if answer != "ID0840;":
            raise FTXError(f"Not an FTX-1 (expected ID0840;): {answer!r}")
        self.require_inhibited()
        if self.query("AI;") != "AI0;":
            raise FTXError("Auto Information must be OFF; power-cycle radio and close other apps")

    def set(self, command: str) -> None:
        if not self.mutable or not SETS.fullmatch(command):
            raise FTXError(f"State-changing command denied: {command!r}")
        self.require_inhibited()
        self._send(command)
        try:
            # Successful set commands are silent. This is only an error window;
            # subsequent query/read-back, not silence, establishes the result.
            answer = self._frame(time.monotonic() + self.timeout)
            if answer is not None:
                raise FTXError(f"Unexpected response to set {command!r}: {answer!r}")
        except (FTXError, OSError, KeyboardInterrupt):
            self.synchronized = False
            raise


@contextmanager
def serial_cat(path: str, baud: int, stopbits: int, *, mutable: bool = False):
    import serial

    if not re.fullmatch(r"/dev/cu\.[A-Za-z0-9._-]+", path):
        raise FTXError("Select an explicit macOS /dev/cu.* CAT-1 device; no auto-probing")
    port = serial.Serial(
        port=None,
        baudrate=baud,
        stopbits=stopbits,
        timeout=0.05,
        write_timeout=1,
        rtscts=False,
        dsrdtr=False,
        xonxoff=False,
        exclusive=True,
    )
    port.dtr = False
    port.rts = False
    port.port = path
    try:
        port.open()
        cat = CAT(port, mutable=mutable)
        cat.identify()
        yield cat
    finally:
        port.close()
