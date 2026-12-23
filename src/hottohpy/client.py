"""TCP client for HottoH stove wifi modules.

The wifi module accepts a single TCP connection. A background thread keeps it
open, polls the stove continuously and sends queued write commands. Callers
read the last received frames (``_info``, ``_data``, ``_data2``) and can
register listeners to be notified when they change.
"""

import collections
import logging
import socket
import threading
import time

from .request import Request

_LOGGER = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL = 1.0
SOCKET_TIMEOUT = 10.0
FRAME_GAP_TIMEOUT = 0.5
RECONNECT_DELAY = 5.0
# A write command that could not be sent within this delay is dropped: turning
# the stove on long after it was asked for would be unexpected.
COMMAND_TIMEOUT = 30.0
FRAME_END = b"\n"
RECV_SIZE = 1024
# DAT page 0 must hold every register up to INDEX_FAN_3_SET_MAX (35).
MIN_DAT0_FIELDS = 36
MIN_INF_FIELDS = 3


class HottohRemoteClient:
    def __init__(
        self,
        address="192.168.4.10",
        port=5001,
        id=0,
        poll_interval=DEFAULT_POLL_INTERVAL,
    ):
        """Create tcp client."""
        self.id = id
        self.address = address
        self.port = port
        self.poll_interval = poll_interval
        self._log = _LOGGER
        self._info = None
        self._data = None
        self._data2 = None
        self._socket = None
        self._thread = None
        self._connected = False
        self._connect_error_logged = False
        # (deadline, parameters), oldest first. Only the client thread removes.
        self._commands = collections.deque()
        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._listeners = []
        self._listeners_lock = threading.Lock()

    # ------------------------------------------------------------------ state

    def is_connected(self):
        return self._connected

    def add_listener(self, listener):
        """Register a callable run (in the client thread) on every change.

        A change is new data from the stove or a connection state change.
        Returns a function that removes the listener.
        """
        with self._listeners_lock:
            self._listeners.append(listener)

        def remove():
            with self._listeners_lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return remove

    def _notify(self):
        with self._listeners_lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:  # noqa: BLE001 - a listener must not kill the loop
                self._log.exception("Error in hottoh listener")

    # --------------------------------------------------------------- commands

    def sendCommand(self, parameters):
        """Queue a write command; it is sent at the start of the next cycle.

        Commands are sent in order, and dropped after COMMAND_TIMEOUT seconds.
        """
        deadline = time.monotonic() + COMMAND_TIMEOUT
        self._commands.append((deadline, list(parameters)))
        self._wake.set()
        return True

    # -------------------------------------------------------------- lifecycle

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._log.debug("Start thread to communicate with the stove")
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self.loop, name="hottohpy-client", daemon=True
        )
        self._thread.start()

    def stop(self, timeout=None):
        """Stop the thread and close the connection.

        With a timeout, wait (at most that many seconds) for the thread to end,
        so the single connection of the wifi module is really released.
        """
        self._stop_event.set()
        self._wake.set()
        sock = self._socket
        if sock is not None:
            try:
                # Unblocks a recv() in progress in the client thread.
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if timeout is not None and self._thread is not None:
            if self._thread is not threading.current_thread():
                self._thread.join(timeout)

    def loop(self):
        while not self._stop_event.is_set():
            if not self._connected:
                self._connect()
            else:
                self._dial()
        self._disconnect()

    def _connect(self):
        try:
            self._log.debug("Try to connect the Stove %s:%s", self.address, self.port)
            sock = socket.create_connection(
                (self.address, self.port), timeout=SOCKET_TIMEOUT
            )
        except OSError as error:
            if not self._connect_error_logged:
                self._log.warning(
                    "Unable to connect to the stove %s:%s: %s (retrying every %ss)",
                    self.address,
                    self.port,
                    error,
                    RECONNECT_DELAY,
                )
                self._connect_error_logged = True
            else:
                self._log.debug("Socket error: %s", error)
            self._stop_event.wait(RECONNECT_DELAY)
            return

        self._socket = sock
        if self._stop_event.is_set():
            # stop() was called while connecting.
            return
        if self._connect_error_logged:
            self._log.info("Connection to the stove %s restored", self.address)
        self._connect_error_logged = False
        self._connected = True
        self._notify()

    def _dial(self):
        try:
            self._wake.clear()
            self._flush_commands()
            info = self._get_data("INF", [""])
            data = self._get_data("DAT", ["0"])
            data2 = self._get_data("DAT", ["2"])
            # Commands queued while reading are sent right away.
            self._flush_commands()
        except OSError as error:
            if not self._stop_event.is_set():
                self._log.warning("Communication error with the stove: %s", error)
            self._close_socket()
            self._connected = False
            self._notify()
            return

        changed = False
        if len(info) >= MIN_INF_FIELDS and info != self._info:
            self._info = info
            changed = True
        if len(data) >= MIN_DAT0_FIELDS and data != self._data:
            self._data = data
            changed = True
        if len(data2) > 1 and data2 != self._data2:
            self._data2 = data2
            changed = True
        if changed:
            self._notify()

        self._wake.wait(self.poll_interval)

    def _flush_commands(self):
        while self._commands:
            deadline, parameters = self._commands[0]
            if time.monotonic() > deadline:
                self._commands.popleft()
                self._log.warning(
                    "Command %s dropped, it could not be sent in time", parameters
                )
                continue
            self._log.debug("Send Command %s", parameters)
            # On OSError the command stays first, for the next connection.
            res = self._set_data(parameters)
            self._commands.popleft()
            self._log.debug("Get Response command %s", res)
            if res and res[0].endswith("DATWERR"):
                # e.g. "#00000C---0006DATWERR;4;3CC8": the stove refused it.
                code = res[1] if len(res) > 2 else "?"
                self._log.warning(
                    "The stove refused the command %s (error %s)", parameters, code
                )

    def _close_socket(self):
        sock, self._socket = self._socket, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _disconnect(self):
        was_connected = self._connected
        self._connected = False
        self._log.debug("Close Stove connection")
        self._close_socket()
        if was_connected:
            self._notify()

    # --------------------------------------------------------------- protocol

    def _request(self, command, mode, parameters):
        sock = self._socket
        if sock is None:
            raise ConnectionError("Not connected to the stove")
        request = Request(command=command, mode=mode, parameters=parameters, id=self.id)
        sock.settimeout(SOCKET_TIMEOUT)
        sock.sendall(request.getRequest())
        return self._extractData(self._read_frame(sock))

    def _read_frame(self, sock):
        sock.settimeout(SOCKET_TIMEOUT)
        buffer = sock.recv(RECV_SIZE)
        if not buffer:
            raise ConnectionError("Connection closed by the stove")
        # A frame may come in several TCP segments: read until the end marker,
        # or until the stove stays silent for a short while.
        while FRAME_END not in buffer:
            sock.settimeout(FRAME_GAP_TIMEOUT)
            try:
                chunk = sock.recv(RECV_SIZE)
            except socket.timeout:
                break
            if not chunk:
                break
            buffer += chunk
        return buffer.decode("ascii", errors="replace").strip()

    def _get_data(self, command, parameters):
        return self._request(command, "R", parameters)

    def _set_data(self, parameters):
        return self._request("DAT", "W", parameters)

    def _set_raw(self, command, mode, parameters):
        return self._request(command, mode, parameters)

    def _extractData(self, data):
        # Split data to an array
        return data.split(";")
