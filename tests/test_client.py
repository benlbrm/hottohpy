"""Tests for hottohpy against a fake stove TCP server."""

import logging
import socket
import threading
import time

import pytest

from hottohpy import Hottoh
from hottohpy.client import COMMAND_TIMEOUT, HottohRemoteClient

# Stove type 0b1001: room 1 sensor enabled, 2 fans (bits 12-13 = "10").
STOVE_TYPE = 9


def dat0_fields(set_temp=200, state=8, on="1", chrono="0"):
    fields = ["0"] * 36
    fields[0] = "#00000C---0000DATR0"
    fields[1] = "9"  # manufacturer CMG
    fields[4] = str(STOVE_TYPE)
    fields[5] = str(state)
    fields[6] = on
    fields[8] = chrono
    fields[9] = "215"  # room 1: 21.5 °C
    fields[10] = str(set_temp)
    fields[21] = "1234"
    fields[28] = "3"
    fields[29] = "5"
    fields[31] = "2"
    return fields


class FakeStove:
    """Single-connection TCP server speaking the HottoH framing."""

    def __init__(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.set_temp = 200
        self.state = 8
        self.chrono = "0"
        self.writes = []
        self.refused = set()
        self.split_frames = False
        self.connections = 0
        self.closed = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.connections += 1
            self.closed.clear()
            self._handle(conn)
            self.closed.set()

    def _handle(self, conn):
        buffer = b""
        with conn:
            while True:
                try:
                    chunk = conn.recv(1024)
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    self._answer(conn, line.decode())

    def _answer(self, conn, request):
        body = request[10:-4]  # strip "#00000C---" and CRC
        command, params = body[4:8], body[8:].split(";")
        if command == "INFR":
            fields = ["#00000C---0000INFR", "1.2.3", "80"]
        elif command == "DATW":
            self.writes.append(params[:2])
            if params[0] in self.refused:
                fields = ["#00000C---0006DATWERR", "4"]
            else:
                if params[0] == "3":
                    self.set_temp = int(params[1])
                fields = ["#00000C---0000DATW", "OK"]
        elif params[0] == "2":
            fields = ["#00000C---0000DATR2", "0", "0", "40", "0", "0"]
        else:
            fields = dat0_fields(self.set_temp, self.state, chrono=self.chrono)
        frame = (";".join(fields) + ";ABCD\n").encode()
        if self.split_frames:
            half = len(frame) // 2
            conn.sendall(frame[:half])
            time.sleep(0.05)
            conn.sendall(frame[half:])
        else:
            conn.sendall(frame)

    def close(self):
        self.server.close()


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def stove():
    fake = FakeStove()
    yield fake
    fake.close()


@pytest.fixture
def hottoh(stove):
    client = Hottoh("127.0.0.1", stove.port, poll_interval=0.1)
    yield client
    client.disconnect(timeout=2)


def test_reads_stove_data(hottoh):
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    assert hottoh.is_connected()
    assert hottoh.get_name() == "Stove CMG"
    assert hottoh.get_firmware() == "1.2.3"
    assert hottoh.get_temperature_room_1() == 21.5
    assert hottoh.get_set_temperature_room_1() == 20.0
    assert hottoh.get_smoke_temperature() == 123.4
    assert hottoh.get_action() == "heating"
    assert hottoh.get_is_on() is True
    assert hottoh.get_set_speed_fan_2() == 2
    assert hottoh.get_air_ex_1() == 40.0


@pytest.mark.parametrize(
    ("state", "action"),
    [
        (53, "error_flame_stop"),
        (54, "error_ignition_failed"),
        (60, "error_ignition_failed"),
        (99, "99"),
    ],
)
def test_alarm_codes(stove, hottoh, state, action):
    """Edilkamin alarms 53 and 54 are named, unknown codes stay raw."""
    stove.state = state
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    assert hottoh.get_action() == action


@pytest.mark.parametrize(
    ("chrono", "is_on"),
    [("0", False), ("1", True), ("2", True), ("5", True), ("", False)],
)
def test_chrono_mode(stove, hottoh, chrono, is_on):
    """Chrono is on for every mode but 0: MCZ and Edilkamin stoves report 2."""
    stove.chrono = chrono
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    assert hottoh.get_chrono_mode() is is_on


def test_frames_split_in_several_segments(stove, hottoh):
    stove.split_frames = True
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    assert hottoh.get_temperature_room_1() == 21.5


def test_fan_number_is_unsigned(hottoh):
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    assert hottoh.getFanNumber() == 2
    assert hottoh.isTempRoom1Enabled()


def test_half_degree_temperature_is_sent_as_integer(stove, hottoh):
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    hottoh.set_temperature(20.5)
    assert wait_for(lambda: hottoh.get_set_temperature_room_1() == 20.5)
    assert ["3", "205"] in stove.writes


def test_commands_are_not_lost(stove, hottoh):
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    for level in range(1, 6):
        hottoh.set_power_level(level)
    assert wait_for(lambda: len(stove.writes) == 5)
    assert [w[1] for w in stove.writes] == ["1", "2", "3", "4", "5"]


def test_listener_called_on_change(stove, hottoh):
    calls = []
    remove = hottoh.add_listener(lambda: calls.append(time.monotonic()))
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    assert wait_for(lambda: len(calls) >= 1)
    # No change: no notification flood.
    time.sleep(0.5)
    settled = len(calls)
    time.sleep(0.5)
    assert len(calls) == settled
    hottoh.set_temperature(22)
    assert wait_for(lambda: len(calls) > settled)
    remove()


def test_disconnect_releases_the_connection(stove, hottoh):
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    start = time.monotonic()
    hottoh.disconnect(timeout=3)
    assert time.monotonic() - start < 2
    assert not hottoh.is_connected()
    assert stove.closed.wait(2)


def test_reconnect_after_disconnect(stove, hottoh):
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    hottoh.disconnect(timeout=3)
    hottoh.connect()
    assert wait_for(hottoh.is_connected)
    assert stove.connections == 2


def test_unreachable_stove_stops_quickly():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens on this port
    client = Hottoh("127.0.0.1", port)
    client.connect()
    time.sleep(0.2)
    assert not client.is_connected()
    start = time.monotonic()
    client.disconnect(timeout=3)
    assert time.monotonic() - start < 1


def test_refused_command_is_logged(stove, hottoh, caplog):
    """A DATWERR answer (ha-hottoh-component#40) is reported, not swallowed."""
    stove.refused = {"8"}
    hottoh.connect()
    assert wait_for(hottoh.has_data)
    with caplog.at_level(logging.WARNING, logger="hottohpy"):
        hottoh.set_chrono_mode_on()
        assert wait_for(lambda: "refused the command" in caplog.text)
    assert "['8', '1']" in caplog.text and "error 4" in caplog.text


def _fail_first_send(client, sent):
    """Replace the socket write: the first call fails like a lost connection."""
    failures = [OSError("connection lost")]

    def set_data(parameters):
        if failures:
            raise failures.pop()
        sent.append(parameters)
        return ["OK"]

    client._set_data = set_data


def test_order_is_kept_after_a_connection_error():
    client = HottohRemoteClient()
    sent = []
    _fail_first_send(client, sent)
    client.sendCommand(["0", "1"])
    client.sendCommand(["0", "0"])
    with pytest.raises(OSError):
        client._flush_commands()
    client._flush_commands()  # once reconnected
    assert sent == [["0", "1"], ["0", "0"]]


def test_old_commands_are_dropped(monkeypatch, caplog):
    client = HottohRemoteClient()
    sent = []
    _fail_first_send(client, sent)
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    client.sendCommand(["0", "1"])
    with pytest.raises(OSError):
        client._flush_commands()
    now[0] += COMMAND_TIMEOUT + 1
    client.sendCommand(["2", "3"])
    with caplog.at_level(logging.WARNING, logger="hottohpy"):
        client._flush_commands()
    assert sent == [["2", "3"]]
    assert "['0', '1'] dropped" in caplog.text
