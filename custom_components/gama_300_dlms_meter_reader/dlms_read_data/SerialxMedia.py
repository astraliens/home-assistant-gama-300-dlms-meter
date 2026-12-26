"""Serial port media for GXDLMSReader, receiving data the same way as GXNet."""
from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

from gurux_net._GXSynchronousMediaBase import _GXSynchronousMediaBase

if TYPE_CHECKING:
    from ..connection import ConnectionSettings

_LOGGER = logging.getLogger(__name__)

# close() cannot interrupt a blocked read, so this limits how long it takes.
_READ_TIMEOUT = 0.2
# Without it a stuck adapter would block a send, and the session lock, forever.
_WRITE_TIMEOUT = 5.0
_READ_SIZE = 1000


class _SessionBuffer(_GXSynchronousMediaBase):
    """Receive buffer of one open port, with the error that ended reading."""

    def fail(self, error: Exception) -> None:
        self.exception = error
        self.setReceived()


class SerialxMedia:
    """The part of IGXMedia that GXDLMSReader uses, on top of serialx."""

    def __init__(self, connection: ConnectionSettings) -> None:
        self.eop = None
        self._connection = connection
        self._lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._buffer = _SessionBuffer(1024)
        self._port = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def _create_port(self):
        # Imported here so that TCP setups never depend on it.
        import serialx

        connection = self._connection
        return serialx.serial_for_url(
            connection.serial_port,
            baudrate=connection.baud_rate,
            byte_size=connection.data_bits,
            parity={
                "none": serialx.Parity.NONE,
                "even": serialx.Parity.EVEN,
                "odd": serialx.Parity.ODD,
            }[connection.parity],
            stopbits={1: serialx.StopBits.ONE, 2: serialx.StopBits.TWO}[
                connection.stop_bits
            ],
            read_timeout=_READ_TIMEOUT,
            write_timeout=_WRITE_TIMEOUT,
        )

    def open(self) -> None:
        self.close()
        port = self._create_port()
        try:
            port.open()
            port.reset_read_buffer()
            self._buffer = _SessionBuffer(1024)
            self._stop = threading.Event()
            thread = threading.Thread(
                target=self._read_loop,
                args=(port, self._buffer, self._stop),
                name="SerialxMedia reader",
                daemon=True,
            )
            self._port = port
            self._thread = thread
            thread.start()
        except BaseException:
            self._port = None
            self._thread = None
            try:
                port.close()
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug("Closing a half-opened port failed", exc_info=True)
            raise

    def close(self) -> None:
        in_reader = threading.current_thread() is self._thread
        # The reader thread must not wait here: close() may be waiting for it.
        if not self._close_lock.acquire(blocking=not in_reader):
            return
        try:
            port, thread = self._port, self._thread
            if port is None:
                return
            self._stop.set()
            if thread is not None and thread is not threading.current_thread():
                thread.join(_READ_TIMEOUT + 2)
            self._port = None
            self._thread = None
            port.close()
        finally:
            self._close_lock.release()

    def isOpen(self) -> bool:
        # Stays True after a read error, so that the port still gets closed.
        port = self._port
        return port is not None and port.is_open

    def send(self, data, receiver=None) -> None:
        port = self._port
        if port is None:
            raise ConnectionError("Invalid connection.")
        buffer = self._buffer
        if buffer.exception is not None:
            raise buffer.exception
        with buffer.getSync():
            buffer.resetLastPosition()
        if not isinstance(data, bytes):
            data = bytes(_GXSynchronousMediaBase.toBytes(data))
        port.write(data)

    def receive(self, args) -> bool:
        buffer = self._buffer
        if buffer.exception is not None:
            raise buffer.exception
        return buffer.receive(args)

    def getSynchronous(self):
        return self._lock

    def _read_loop(self, port, buffer: _SessionBuffer, stop: threading.Event) -> None:
        try:
            while not stop.is_set():
                data = port.read(_READ_SIZE)
                if data:
                    self._handle_received(buffer, bytearray(data))
        except Exception as err:  # pylint: disable=broad-except
            if not stop.is_set():
                _LOGGER.debug("Reading from the serial port failed", exc_info=True)
                buffer.fail(err)

    def _handle_received(self, buffer: _SessionBuffer, data: bytearray) -> None:
        # Nobody is waiting for a reply: drop the data, as GXNet does.
        if not self._lock.locked():
            buffer.resetReceivedSize()
            return
        with buffer.getSync():
            buffer.appendData(data, 0, len(data))
            if self.eop:
                terminator = _GXSynchronousMediaBase.toBytes(self.eop)
                if _GXSynchronousMediaBase.indexOf(data, terminator, 0, len(data)) == -1:
                    return
            buffer.setReceived()
