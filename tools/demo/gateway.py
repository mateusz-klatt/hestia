"""A made-up Keemple gateway for the App Review demo (mateusz-klatt/vesta#135).

It connects to a standalone hestia on this machine, reports a synthetic home and answers commands the way
the real gateway does (``docs/PROTOCOL.md``), so every device control works without any hardware. It also plays
the infrared transmitter on a pseudo-terminal, so the A/C controls work too.

Run it beside a demo hestia on a dedicated port (never production's default ``8925``)::

    HESTIA_DEMO=1 HESTIA_LISTEN_PORT=18925 HESTIA_FLIPPER_DEV=/tmp/demo-ir python -m tools.demo.gateway

``HESTIA_DEMO=1`` is required and production's default port ``8925`` is refused: a real home's hestia listens
on ``8925`` and would take these devices for its own. hestia itself also needs ``HESTIA_MODE=standalone``,
``HESTIA_LISTEN_PORT=18925`` (or another dedicated port), and ``HESTIA_FLIPPER=1``.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import errno
import fcntl
import logging
import os
import signal
import sys
import tty

from hestia import flipper
from hestia.protocol import Deframer, Frame, build_frame, tlv
from hestia.state import tlv_value

log = logging.getLogger("hestia.demo.gateway")

HOST = "127.0.0.1"
PRODUCTION_PORT = 8925
DEFAULT_DEMO_PORT = 18925
SERIAL = b"DEMO00000001"
RETRY_SECS = 1.0
REPORT_SECS = 300.0      # repeat all reports, so that no device looks silent


def _validate_demo_port(port: int) -> int:
    """Refuse production Hestia's default device port so the demo cannot attach to a real home."""
    if port == PRODUCTION_PORT:
        raise ValueError(
            f"refusing port {PRODUCTION_PORT}: that is Hestia's production device port; "
            f"run the demo Hestia on a dedicated port (e.g. HESTIA_LISTEN_PORT={DEFAULT_DEMO_PORT})."
        )
    if not 1 <= port <= 65535:
        raise ValueError(f"invalid demo listen port: {port}")
    return port


def _switch(on: bool) -> bytes:
    return bytes([0x25, 0x03, 0xFF if on else 0x00])


def _gang(endpoint: int, on: bool) -> bytes:
    return bytes([0x60, 0x0D, endpoint, 0x00]) + _switch(on)


def _level(percent: int) -> bytes:
    return bytes([0x26, 0x03, percent, 0x00, 0xFE])


def _setpoint(celsius: int) -> bytes:
    return bytes([0x43, 0x03, 0x01, 0x04, 0x00, 0x00, 0x00, celsius])


def _temperature(celsius: int) -> bytes:
    return bytes([0x31, 0x05, 0x01, 0x04, 0x00, 0x00, 0x00, celsius])


def _mode(on: bool) -> bytes:
    return bytes([0x40, 0x03, 0x01 if on else 0x00])


def _battery(percent: int) -> bytes:
    return bytes([0x80, 0x03, percent])


def _sensor(kind: int, *state: int) -> bytes:
    return bytes([0x71, 0x05, 0x00, 0x00, 0x00, 0xFF, kind, *state])


def _watts(watts: int) -> bytes:
    return b"\x32\x02\xa1\x4a" + watts.to_bytes(2, "big") + bytes(4)


def _energy(hundredths_kwh: int) -> bytes:
    return b"\x32\x02\x21\x44" + hundredths_kwh.to_bytes(4, "big") + bytes(6)


PLUG_WATTS = 42


def demo_home() -> "dict[int, dict[str, bytes]]":
    """The devices at the start: node -> {attribute name -> its current report}."""
    return {
        2: {"switch": _switch(True)},
        3: {"switch": _switch(False)},
        4: {"gang1": _gang(1, True), "gang2": _gang(2, False)},
        5: {"level": _level(80)},
        6: {"level": _level(0)},
        7: {"setpoint": _setpoint(21), "mode": _mode(True), "temperature": _temperature(20)},
        8: {"setpoint": _setpoint(18), "mode": _mode(False), "temperature": _temperature(19)},
        9: {"contact": _sensor(0x06, 0x17, 0x00), "battery": _battery(95)},
        10: {"contact": _sensor(0x06, 0x17, 0x00), "battery": _battery(88)},
        11: {"motion": _sensor(0x07, 0x00), "battery": _battery(76)},
        12: {"watts": _watts(PLUG_WATTS), "energy": _energy(1234), "switch": _switch(True)},
        13: {"smoke": _sensor(0x01, 0x00), "battery": _battery(100)},
        14: {"water": _sensor(0x05, 0x00, 0x01, 0x02), "battery": _battery(91)},
    }


def commands_in(frame: Frame) -> "list[tuple[int, bytes]]":
    """The ``(node, attribute)`` commands in a single ``[1e 07]`` or a batch ``[1e 32]``."""
    if (frame.type, frame.cmd) == (0x1E, 0x07):
        node, attr = tlv_value(frame, 0x0047), tlv_value(frame, 0x0046)
        return [(node[0], attr)] if node and attr else []
    if (frame.type, frame.cmd) != (0x1E, 0x32):
        return []
    found, rest = [], tlv_value(frame, 0x005A) or b""
    while len(rest) >= 4:                                   # <idx> 01 <length> <node> <attribute>
        end = 4 + rest[2]
        if end > len(rest):
            return []
        found.append((rest[3], rest[4:end]))
        rest = rest[end:]
    return found if not rest else []


class DemoGateway:
    """Keeps the state of the made-up home. It survives a reconnect, as the real devices' state does."""

    def __init__(self) -> None:
        self.home = demo_home()
        self._seq = 0

    def _event(self, node: int, report: bytes) -> bytes:
        self._seq = self._seq % 100 + 1
        return build_frame(0x1E, 0x09, tlv(0x0047, bytes([node])) + tlv(0x0046, report)
                           + tlv(0x001F, self._seq.to_bytes(2, "big")))

    def greeting(self) -> bytes:
        """Hello, registration and roster. hestia accepts the roster's nodes at their first report."""
        roster = b"".join(bytes([node, 1 if "battery" in reports else 0]) for node, reports in self.home.items())
        return (build_frame(0x66, 0x01) + build_frame(0x64, 0x02, tlv(0x0002, SERIAL))
                + build_frame(0x1E, 0x15, tlv(0x004D, roster)))

    def all_reports(self) -> bytes:
        return b"".join(self._event(node, report) for node, reports in self.home.items()
                        for report in reports.values())

    def answer(self, frame: Frame) -> bytes:
        return b"".join(self._event(node, report) for node, attr in commands_in(frame) if node in self.home
                        for report in self._apply(self.home[node], attr))

    @staticmethod
    def _apply(device: "dict[str, bytes]", attr: bytes) -> "list[bytes]":
        """Carry out one command. Returns what the device reports: relays and thermostat settings are only
        stored, because the real ones don't report them either."""
        match tuple(attr):
            case (0x26, 0x01, percent) if "level" in device:
                device["level"] = _level(percent)
                return [device["level"]]
            case (0x25, 0x01, value) if "switch" in device:
                device["switch"] = _switch(value == 0xFF)
                if "watts" in device:
                    device["watts"] = _watts(PLUG_WATTS if value == 0xFF else 0)
                    return [device["watts"]]
            case (0x25, 0x01, value) if any(k.startswith("gang") for k in device):
                on = value == 0xFF
                reports = []
                for key in device:
                    if key.startswith("gang"):
                        device[key] = _gang(int(key[4:]), on)
                        reports.append(device[key])
                return reports
            case (0x60, 0x0D, 0x00, endpoint, 0x25, 0x01, value) if f"gang{endpoint}" in device:
                device[f"gang{endpoint}"] = _gang(endpoint, value == 0xFF)
            case (0x43, 0x01, 0x01, 0x22, high, low) if "setpoint" in device:
                device["setpoint"] = _setpoint(min(255, max(0, round((high * 256 + low) / 10))))
            case (0x40, 0x01, value) if "mode" in device:
                device["mode"] = _mode(value != 0)
            case (0x40, 0x02) if "mode" in device:
                return [device["mode"]]
            case (0x31, 0x04, 0x01) if "temperature" in device:
                return [device["temperature"]]
        return []

    async def _repeat_reports(self, writer, every: float) -> None:
        while True:
            writer.write(self.all_reports())
            await writer.drain()
            await asyncio.sleep(every)

    async def connect(self, port: int, report_secs: float = REPORT_SECS) -> None:
        """One connection, until hestia closes it."""
        _validate_demo_port(port)
        reader, writer = await asyncio.open_connection(HOST, port)
        log.info("connected to hestia on port %d", port)
        reports = None
        try:
            writer.write(self.greeting())
            reports = asyncio.create_task(self._repeat_reports(writer, report_secs))
            deframer = Deframer()
            while data := await reader.read(4096):
                for body in deframer.feed(data):
                    writer.write(self.answer(Frame(body)))
                await writer.drain()
        finally:
            if reports is not None:
                reports.cancel()
                await asyncio.gather(reports, return_exceptions=True)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def run(self, port: int, retry_secs: float = RETRY_SECS) -> None:
        """Stay connected: hestia may start later than this, and may restart."""
        _validate_demo_port(port)
        while True:
            try:
                await self.connect(port)
                log.info("hestia closed the connection")
            except OSError as exc:
                log.info("hestia isn't reachable: %s", exc)
            await asyncio.sleep(retry_secs)


def _is_dangling_symlink(path: str) -> bool:
    """True only when ``path`` is a symlink whose target is definitively absent (ENOENT / ENOTDIR).

    Other errors (such as ``EACCES`` or ``ELOOP``) are treated as protected so an unreadable live
    symlink is never replaced."""
    if not os.path.islink(path):
        return False
    try:
        os.stat(path)
        return False
    except OSError as exc:
        return exc.errno in (errno.ENOENT, errno.ENOTDIR)


class DemoTransmitter:
    """The Flipper's side of :mod:`hestia.flipper`, on a pseudo-terminal: every command succeeds."""

    START = b"start_rpc_session\r"

    def __init__(self, link: str) -> None:
        self.link = link
        self._buf = bytearray()
        self._rpc = False
        self._pty_path: str | None = None

    @contextmanager
    def _dir_lock(self) -> Iterator[None]:
        parent = os.path.dirname(os.path.abspath(self.link))
        fd = os.open(parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _unlink_owned_locked(self) -> None:
        try:
            if self._pty_path is not None and os.readlink(self.link) == self._pty_path:
                os.unlink(self.link)
        except OSError:
            pass

    def open(self) -> None:
        """Create the terminal and link it at ``link``.

        Refuses to replace a real file, device, or live symlink (such as real hardware or another running
        demo instance); replaces only a dangling symlink left behind by a crashed run.
        """
        with self._dir_lock():
            if os.path.lexists(self.link) and not _is_dangling_symlink(self.link):
                raise FileExistsError(self.link)
            self._master, self._slave = os.openpty()         # keep both ends: reads fail when no one holds the slave
            linked = False
            try:
                tty.setraw(self._slave)
                self._pty_path = os.ttyname(self._slave)
                if os.path.islink(self.link):
                    os.unlink(self.link)
                os.symlink(self._pty_path, self.link)
                linked = True
                asyncio.get_running_loop().add_reader(self._master, self._on_readable)
            except BaseException:
                if linked:
                    self._unlink_owned_locked()
                try:
                    os.close(self._master)
                finally:
                    os.close(self._slave)
                raise

    def close(self) -> None:
        try:
            asyncio.get_running_loop().remove_reader(self._master)
            try:
                with self._dir_lock():
                    self._unlink_owned_locked()
            except FileNotFoundError:
                pass
        finally:
            try:
                os.close(self._master)
            finally:
                os.close(self._slave)

    def _on_readable(self) -> None:
        if reply := self.feed(os.read(self._master, 4096)):
            os.write(self._master, reply)

    def feed(self, data: bytes) -> bytes:
        """Take bytes from hestia, return the replies."""
        self._buf += data
        start = self._buf.rfind(self.START)
        if start >= 0:                                       # also restarts a session that hestia gave up
            del self._buf[:start + len(self.START)]
            self._rpc = True
        if not self._rpc:
            del self._buf[:-len(self.START)]                 # text commands: no reply is needed
            return b""
        out = b""
        try:
            while self._rpc and (body := flipper._take_frame(self._buf)) is not None:
                number = flipper._scalar(body, flipper._F_COMMAND_ID) or 0
                ok = flipper._f_varint(flipper._F_COMMAND_ID, number)   # a left-out status means OK
                out += flipper._varint(len(ok)) + ok
                self._rpc = not flipper._main_frame(number, flipper._APP_EXIT, b"").endswith(body)
        except flipper.FlipperError:                         # text while a session was still open
            self._buf.clear()
            self._rpc = False
        return out


async def main(env=os.environ) -> None:
    if env.get("HESTIA_DEMO") != "1":
        sys.exit("refusing: set HESTIA_DEMO=1, and only beside a demo hestia. "
                 "This adds made-up devices to the hestia on this machine.")
    try:
        port = _validate_demo_port(int(env.get("HESTIA_LISTEN_PORT", str(DEFAULT_DEMO_PORT))))
    except ValueError as exc:
        sys.exit(str(exc))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    link = env.get("HESTIA_FLIPPER_DEV")
    transmitter = DemoTransmitter(link) if link else None
    if transmitter:
        transmitter.open()
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    sigterm_installed = False
    if task is not None:
        try:
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
            sigterm_installed = True
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await DemoGateway().run(port)
    finally:
        if sigterm_installed:
            loop.remove_signal_handler(signal.SIGTERM)
        if transmitter:
            transmitter.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
