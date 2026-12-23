"""The wire framing never lets a peer pin a thread: a peer that stops reading, or drips bytes, hits a deadline."""
import json
import socket
import threading
import time

import pytest

import connections


@pytest.fixture
def pair():
    a, b = socket.socketpair()
    yield a, b
    a.close()
    b.close()


def test_roundtrip_large_message(pair):
    a, b = pair
    data = ["x" * 1000] * 5000
    t = threading.Thread(target=connections.send, args=(a, data))
    t.start()
    assert connections.receive(b) == data
    t.join()
    assert a.gettimeout() is None                  # left blocking, as before


def test_send_to_peer_that_stops_reading_raises(pair, monkeypatch):
    a, b = pair
    monkeypatch.setattr(connections, "SEND_GRACE", 0.3)
    monkeypatch.setattr(connections, "MIN_RATE", 1e9)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        connections.send(a, "x" * 20_000_000)
    assert time.monotonic() - started < 3
    with pytest.raises(OSError):                   # the half-written stream cannot be reused
        connections.send(a, "next")


def test_send_deadline_is_total_not_per_segment(pair, monkeypatch):
    a, b = pair
    monkeypatch.setattr(connections, "SEND_GRACE", 0.5)
    monkeypatch.setattr(connections, "MIN_RATE", 1e9)
    stop = threading.Event()

    def sip():
        while not stop.is_set():
            b.recv(4096)
            time.sleep(0.02)
    t = threading.Thread(target=sip, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        connections.send(a, "x" * 20_000_000)
    assert time.monotonic() - started < 3
    stop.set()


@pytest.mark.parametrize("prefix", [b"", b"0000000500"])
def test_receive_drip_hits_the_total_deadline(pair, monkeypatch, prefix):
    a, b = pair
    monkeypatch.setattr(connections, "_receive_grace", lambda timeout: 0.4)
    monkeypatch.setattr(connections, "MIN_RATE", 1e9)
    payload = prefix + b"0" * 9 if not prefix else prefix + b" " * 499
    stop = threading.Event()

    def drip():
        a.sendall(payload[:max(1, len(prefix))])
        for i in range(max(1, len(prefix)), len(payload)):
            if stop.wait(0.1):
                return
            try:
                a.sendall(payload[i:i + 1])
            except OSError:
                return
    t = threading.Thread(target=drip, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises((RuntimeError, TimeoutError), match="too slow|[Tt]imeout"):
        connections.receive(b, timeout=5)
    assert time.monotonic() - started < 3
    stop.set()
    t.join()


def test_idle_is_still_the_star_sentinel_and_slow_but_live_works(pair):
    a, b = pair
    assert connections.receive(b, timeout=0.05) == "*"
    body = json.dumps({"k": 1}).encode()
    frame = str(len(body)).zfill(10).encode() + body

    def slow():
        for i in range(0, len(frame), 3):
            a.sendall(frame[i:i + 3])
            time.sleep(0.02)
    t = threading.Thread(target=slow)
    t.start()
    assert connections.receive(b, timeout=1) == {"k": 1}
    t.join()
