"""Schlanker asynchroner Modbus-Client (RTU over TCP, Modbus TCP oder RTU seriell).

Bewusst ohne pymodbus/pyserial: keine Versionskonflikte mit der Modbus-Integration
von Home Assistant. Alle Zugriffe laufen über ein Lock, damit sich Anfragen auf dem
RS485-Bus nie überschneiden.

Seriell (USB-RS485-Stick, /dev/ttyUSB0, /dev/serial/by-id/…) wird direkt über
termios angesprochen (Linux/macOS), 8N1 mit wählbarer Baudrate.
"""

from __future__ import annotations

import asyncio
import glob
import logging
import os
import struct

_LOGGER = logging.getLogger(__name__)

PROTO_RTU_OVER_TCP = "rtuovertcp"
PROTO_TCP = "tcp"
PROTO_SERIAL = "rtuserial"

BAUDRATES = [2400, 4800, 9600, 19200, 38400, 57600, 115200]
DEFAULT_BAUDRATE = 9600

# Am USB-Stick fehlen die Pausen, die ein Netzwerk-Gateway von selbst mitbringt. Die Steuerung der WP
# braucht zwischen zwei Anfragen etwas Luft, sonst kann sich ihre Schnittstelle aufhängen.
GAP_TCP = 0.04      # s Pause nach jeder Anfrage (Gateway)
GAP_SERIAL = 0.25   # s Pause nach jeder Anfrage (USB-Stick)
MAX_REGS_SERIAL = 30  # Register je Anfrage am USB-Stick: lange Antworten (60 Register = 125 Byte) brachten die
                      # Schnittstelle der WP zum Hängen (sie sendet dann endlos 00…78 und braucht einen Neustart)
BUSY_BYTES = 64       # so viele unaufgefordert empfangene Bytes = Bus belegt, dann nicht dazwischensenden
RECOVER_SERIAL = 2.0  # s Ruhe auf dem Bus nach einem Fehler (Timeout, CRC …), bevor wieder gesendet wird


class ModbusError(Exception):
    """Fehler bei der Kommunikation."""


def serial_ports() -> list[str]:
    """Vorhandene serielle Schnittstellen, stabile Namen (/dev/serial/by-id) zuerst. Blockiert kurz (Executor)."""
    by_id = sorted(glob.glob("/dev/serial/by-id/*"))
    linked = {os.path.realpath(p) for p in by_id}
    raw = sorted(p for pat in ("/dev/ttyUSB*", "/dev/ttyACM*", "/dev/ttyAMA*", "/dev/ttyS[0-9]*",
                               "/dev/cu.usbserial*", "/dev/cu.usbmodem*")
                 for p in glob.glob(pat) if os.path.realpath(p) not in linked)
    return by_id + raw


class _SerialPort:
    """Serielle Schnittstelle als (StreamReader, Writer) – Writer mit write/drain/close wie asyncio.StreamWriter."""

    def __init__(self, fd: int, reader: asyncio.StreamReader, loop: asyncio.AbstractEventLoop) -> None:
        self._fd, self._reader, self._loop = fd, reader, loop
        self._buf = bytearray()
        self._closing = False
        loop.add_reader(fd, self._on_readable)

    @classmethod
    def open(cls, device: str, baudrate: int) -> tuple[asyncio.StreamReader, "_SerialPort"]:
        import fcntl
        import termios

        speed = getattr(termios, f"B{baudrate}", None)
        if speed is None:
            raise ModbusError(f"Baudrate {baudrate} wird nicht unterstützt")
        fd = os.open(device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # kein zweites Programm auf demselben Bus
            except OSError as err:
                raise ModbusError(f"{device} ist von einem anderen Programm belegt") from err
            attrs = termios.tcgetattr(fd)
            attrs[0] = 0  # iflag: roh, kein XON/XOFF, keine CR/NL-Umsetzung
            attrs[1] = 0  # oflag: roh
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # 8N1, keine Modemleitungen
            attrs[3] = 0  # lflag: kein Echo, nicht kanonisch
            attrs[4] = attrs[5] = speed
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            termios.tcflush(fd, termios.TCIOFLUSH)
        except BaseException:
            os.close(fd)
            raise
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(loop=loop)
        return reader, cls(fd, reader, loop)

    def _on_readable(self) -> None:
        try:
            data = os.read(self._fd, 512)
        except BlockingIOError:
            return
        except OSError as err:  # z. B. Stick abgezogen
            self._reader.set_exception(ModbusError(f"Serielle Schnittstelle: {err!r}"))
            self.close()
            return
        if data:
            self._reader.feed_data(data)

    def _flush(self) -> None:
        while self._buf:
            try:
                n = os.write(self._fd, self._buf)
            except BlockingIOError:
                return
            del self._buf[:n]

    def write(self, data: bytes) -> None:
        if self._closing:
            raise ModbusError("Serielle Schnittstelle geschlossen")
        self._buf += data
        self._flush()

    async def drain(self) -> None:
        while self._buf:
            if self._closing:
                raise ModbusError("Serielle Schnittstelle geschlossen")
            fut = self._loop.create_future()
            self._loop.add_writer(self._fd, lambda: fut.done() or fut.set_result(None))
            try:
                await fut
            finally:
                self._loop.remove_writer(self._fd)
            self._flush()

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._loop.remove_reader(self._fd)
        self._loop.remove_writer(self._fd)
        try:
            os.close(self._fd)  # gibt auch den flock frei
        except OSError:
            pass

    async def wait_closed(self) -> None:
        return None


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def client_from_config(d: dict) -> "AvarmaModbus":
    """Client aus entry.data: Netzwerk-Gateway (host/port) oder serielle Schnittstelle (device/baudrate)."""
    from .const import CONF_BAUDRATE, CONF_DEVICE, CONF_PROTOCOL, CONF_SLAVE

    if d.get(CONF_PROTOCOL) == PROTO_SERIAL:
        return AvarmaModbus(d[CONF_DEVICE], 0, d[CONF_SLAVE], PROTO_SERIAL,
                            baudrate=d.get(CONF_BAUDRATE, DEFAULT_BAUDRATE))
    return AvarmaModbus(d["host"], d["port"], d[CONF_SLAVE], d[CONF_PROTOCOL])


class AvarmaModbus:
    """Modbus-Master für genau eine Wärmepumpe."""

    def __init__(self, host: str, port: int, slave: int, protocol: str, timeout: float = 3.0,
                 baudrate: int = DEFAULT_BAUDRATE) -> None:
        """host = IP des Gateways bzw. bei PROTO_SERIAL der Gerätepfad (port wird dann nicht benutzt)."""
        self.host, self.port, self.slave, self.protocol = host, port, slave, protocol
        self.timeout = timeout
        self.baudrate = int(baudrate)
        self.is_serial = protocol == PROTO_SERIAL
        self._gap = GAP_SERIAL if self.is_serial else GAP_TCP
        self._busy_warned = False
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | _SerialPort | None = None
        self._lock = asyncio.Lock()
        self._tid = 0

    async def _connect(self) -> None:
        if self._writer is not None and not self._writer.is_closing():
            return
        if self.protocol == PROTO_SERIAL:
            try:
                self._reader, self._writer = _SerialPort.open(self.host, self.baudrate)
            except OSError as err:
                raise ModbusError(f"{self.host} lässt sich nicht öffnen: {err.strerror or err!r}") from err
            return
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), self.timeout
        )

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        self._reader = self._writer = None

    async def _on_error(self, err: BaseException) -> None:
        """Nach einem Fehler: Gateway neu verbinden; am USB-Stick den Port offen lassen und dem Bus Ruhe gönnen."""
        hard = isinstance(err, OSError) and not isinstance(err, TimeoutError)  # Timeout ist in Python ≥ 3.11 ein OSError
        if not self.is_serial or hard or self._writer is None or self._writer.is_closing():
            await self.close()
        if self.is_serial:
            _LOGGER.debug("Fehler auf dem Bus (%r), %s s Pause", err, RECOVER_SERIAL)
            await asyncio.sleep(RECOVER_SERIAL)

    async def _read_rtu_head(self, fc_req: int) -> bytes:
        """Liest Adresse, Funktionscode und drittes Byte der RTU-Antwort.

        Störbytes davor (typisch 0x00, wenn die WP ihren RS485-Sender einschaltet) werden übersprungen:
        Gesucht wird die Folge <Slave-Adresse> <Funktionscode der Anfrage bzw. | 0x80>.
        """
        assert self._reader is not None
        ok_fc = (fc_req, fc_req | 0x80)
        buf = bytearray(await self._reader.readexactly(2))
        skipped = bytearray()
        while not (buf[0] == self.slave and buf[1] in ok_fc):
            skipped.append(buf.pop(0))
            if len(skipped) > 32:
                raise ModbusError(f"Kein gültiger Antwortanfang, verworfen: {skipped.hex(' ')}")
            buf += await self._reader.readexactly(1)
        if skipped:
            _LOGGER.debug("Störbytes vor der Antwort übersprungen: %s", skipped.hex(" "))
        return bytes(buf) + await self._reader.readexactly(1)

    async def _drain_input(self) -> None:
        """Verwirft übrig gebliebene Bytes (z. B. verspätete Antworten)."""
        assert self._reader is not None
        total = 0
        while True:
            try:
                data = await asyncio.wait_for(self._reader.read(256), 0.02)
            except asyncio.TimeoutError:
                self._busy_warned = False
                return
            if not data:
                raise ModbusError("Verbindung geschlossen")
            _LOGGER.debug("verworfen %s", data.hex(" "))
            total += len(data)
            if self.is_serial and total >= BUSY_BYTES:
                if not self._busy_warned:
                    self._busy_warned = True
                    _LOGGER.warning(
                        "RS485-Bus belegt: Es kommen ununterbrochen Daten an (%s). Vermutlich hängt die Schnittstelle "
                        "der Wärmepumpe und sendet endlos – Wärmepumpe kurz stromlos machen. Bis dahin sendet die "
                        "Integration nichts.", data[:16].hex(" "))
                raise ModbusError("Bus belegt – es wird nicht gesendet")

    async def _transact(self, pdu: bytes) -> bytes:
        """Sendet eine PDU und liefert die Antwort-PDU (ohne Adresse/CRC)."""
        await self._connect()
        assert self._reader is not None and self._writer is not None
        await self._drain_input()
        if self.protocol == PROTO_TCP:
            self._tid = (self._tid + 1) & 0xFFFF
            self._writer.write(struct.pack(">HHHB", self._tid, 0, len(pdu) + 1, self.slave) + pdu)
            await self._writer.drain()
            head = await asyncio.wait_for(self._reader.readexactly(7), self.timeout)
            tid, _pid, length, unit = struct.unpack(">HHHB", head)
            body = await asyncio.wait_for(self._reader.readexactly(length - 1), self.timeout)
            if tid != self._tid or unit != self.slave:
                raise ModbusError("Antwort passt nicht zur Anfrage")
            resp = body
        else:
            frame = bytes([self.slave]) + pdu
            frame += struct.pack("<H", crc16(frame))
            _LOGGER.debug("TX %s", frame.hex(" "))
            self._writer.write(frame)
            await self._writer.drain()
            head = await asyncio.wait_for(self._read_rtu_head(pdu[0]), self.timeout)
            fc = head[1]
            if fc & 0x80:
                rest = await asyncio.wait_for(self._reader.readexactly(2), self.timeout)
                frame_in = head + rest
            elif fc == 0x03:
                rest = await asyncio.wait_for(self._reader.readexactly(head[2] + 2), self.timeout)
                frame_in = head + rest
            else:  # 0x06 (Echo) bzw. 0x10 (Adresse + Anzahl): 8 Byte
                rest = await asyncio.wait_for(self._reader.readexactly(5), self.timeout)
                frame_in = head + rest
            _LOGGER.debug("RX %s", frame_in.hex(" "))
            if crc16(frame_in[:-2]) != struct.unpack("<H", frame_in[-2:])[0]:
                raise ModbusError("CRC-Fehler")
            resp = frame_in[1:-2]
        if resp[0] & 0x80:
            raise ModbusError(f"Modbus-Exception {resp[1]} (Funktion {resp[0] & 0x7F})")
        if resp[0] != pdu[0]:
            raise ModbusError("Falscher Funktionscode in Antwort")
        return resp

    async def read_holding(self, address: int, count: int) -> list[int]:
        """Liest count Register; am USB-Stick in Stücken von höchstens MAX_REGS_SERIAL."""
        if not self.is_serial or count <= MAX_REGS_SERIAL:
            return await self._read_holding_once(address, count)
        out: list[int] = []
        for start in range(address, address + count, MAX_REGS_SERIAL):
            out += await self._read_holding_once(start, min(MAX_REGS_SERIAL, address + count - start))
        return out

    async def _read_holding_once(self, address: int, count: int) -> list[int]:
        async with self._lock:
            try:
                resp = await self._transact(struct.pack(">BHH", 0x03, address, count))
                if resp[1] != 2 * count:
                    raise ModbusError("Falsche Anzahl Bytes")
                return list(struct.unpack(f">{count}H", resp[2:2 + 2 * count]))
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ModbusError) as err:
                await self._on_error(err)
                raise ModbusError(f"Lesen {address}+{count}: {err!r}") from err
            finally:
                await asyncio.sleep(self._gap)

    async def write_registers(self, address: int, values: list[int]) -> None:
        """Mehrere Register mit Funktion 0x10 schreiben (z. B. Uhrzeit: Datum + Zeit in einem Rutsch)."""
        vals = [v & 0xFFFF for v in values]
        pdu = struct.pack(f">BHHB{len(vals)}H", 0x10, address, len(vals), 2 * len(vals), *vals)
        async with self._lock:
            try:
                resp = await self._transact(pdu)
                if struct.unpack(">HH", resp[1:5]) != (address, len(vals)):
                    raise ModbusError("Antwort auf 0x10 passt nicht")
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ModbusError) as err:
                await self._on_error(err)
                raise ModbusError(f"Schreiben {address}+{len(vals)}: {err!r}") from err
            finally:
                await asyncio.sleep(self._gap)

    async def write_register(self, address: int, value: int) -> None:
        value &= 0xFFFF
        async with self._lock:
            try:
                resp = await self._transact(struct.pack(">BHH", 0x06, address, value))
                if struct.unpack(">HH", resp[1:5]) != (address, value):
                    raise ModbusError("Schreib-Echo passt nicht")
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ModbusError) as err:
                await self._on_error(err)
                raise ModbusError(f"Schreiben {address}={value}: {err!r}") from err
            finally:
                await asyncio.sleep(self._gap)
