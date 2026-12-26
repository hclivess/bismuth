"""Length-prefixed JSON framing over a socket — the legacy Bismuth wire protocol.

Every legacy peer-to-peer message is a JSON value preceded by a fixed-width,
zero-padded ASCII length header (``SLEN`` = 10 bytes). :func:`send` serialises a
Python object to JSON, prepends the header, and writes both in one ``sendall``.
:func:`receive` reads the header, then the exact number of payload bytes, and
returns the parsed object — or the sentinel string ``"*"`` on a *logical*
timeout (no data arrived within ``timeout`` seconds, which is normal idle, not an
error).

Two implementations of :func:`receive` are defined depending on the platform:

  * On Linux, ``select.poll`` is used (the pre-computed ``*_FLAGS`` masks classify
    readiness vs. hangup/error).
  * Elsewhere, ``select.select`` is used.

Both block (``setblocking(1)``) and raise on EOF / socket error. This module is
imported very widely (the foundation of the legacy networking stack), so the
framing and error behaviour here are kept byte-for-byte stable.

Every message also has a TOTAL deadline (:func:`message_deadline`): a peer that
stops reading, or that drips one byte per poll, would otherwise pin its handler
thread forever.
"""
import select
import socket
import json
import platform
import time

# Logical timeout
LTIMEOUT = 45
# Fixed header length
SLEN = 10
# Upper bound on a single framed payload. A peer declares the length in the 10-byte header before any bytes are
# read. 100 MB comfortably exceeds any legitimate legacy message (largest is a block-sync segment batch).
MAX_PAYLOAD = 100 * 1024 * 1024
# Bound for everything that is not a batch of blocks or transactions: commands, heights, hashes, addresses.
MAX_SMALL = 1024 * 1024
CHUNK = 64 * 1024


# Slowest transfer rate a peer may sustain on one message, on top of a fixed grace period. Low enough for
# Tor; high enough that holding a thread costs the peer real bandwidth.
MIN_RATE = 16 * 1024
SEND_GRACE = 60


def message_deadline(size: int, grace: float) -> float:
    """Total seconds one message of `size` bytes may take."""
    return grace + size / MIN_RATE


def _remaining(deadline: float, timeout: float) -> float:
    """Seconds to wait for the next chunk: the per-chunk timeout, cut short by the message's deadline."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Peer too slow, message deadline exceeded")
    return min(timeout, left)


def _payload_deadline(size, timeout, max_seconds):
    """When the payload must be complete. ``max_seconds``: what the caller can spend on it, however large it is."""
    seconds = message_deadline(size, _receive_grace(timeout))
    return time.monotonic() + (seconds if max_seconds is None else min(seconds, max_seconds))


def _receive_grace(timeout: float) -> float:
    return max(2 * timeout, 10)


def _validate_data_len(data_len: int, max_len: int = MAX_PAYLOAD) -> None:
    """Reject a framed payload length that is negative or exceeds ``max_len``."""
    if data_len < 0:
        raise ValueError(f"Invalid data length: {data_len}")
    if data_len > max_len:
        raise ValueError(f"Data too large: {data_len} bytes")


def send(sdef, data, slen: int = SLEN) -> None:
    """Send JSON data with fixed-length header. Raises TimeoutError when the peer does not take it in time."""
    # Serialize data once and encode
    json_data = json.dumps(data).encode("utf-8")
    # Create header with length
    header = str(len(json_data)).encode("utf-8").zfill(slen)
    # Send header + data in one call. A socket timeout bounds sendall() as a whole, not each segment.
    sdef.settimeout(message_deadline(len(json_data), SEND_GRACE))
    try:
        sdef.sendall(header + json_data)
    except TimeoutError:
        # An unknown part of the frame went out, so the stream is unusable: make every later use fail at once.
        try:
            sdef.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        raise TimeoutError("Peer is not reading, send deadline exceeded") from None
    finally:
        try:
            sdef.setblocking(1)
        except OSError:
            pass


if "Linux" in platform.system():
    # Pre-compute flag combinations for faster checks
    READ_OR_ERROR = select.POLLIN | select.POLLPRI | select.POLLHUP | select.POLLERR | select.POLLNVAL
    ERROR_FLAGS = select.POLLHUP | select.POLLERR | select.POLLNVAL
    READ_FLAGS = select.POLLIN | select.POLLPRI


    def receive(sdef, slen: int = SLEN, timeout: int = LTIMEOUT, max_len: int = MAX_PAYLOAD, max_seconds=None):
        """Receive JSON data with fixed-length header using poll (Linux)."""
        poller = select.poll()
        poller.register(sdef, READ_OR_ERROR)

        try:
            sdef.setblocking(1)
            timeout_ms = timeout * 1000

            # Wait for header
            ready = poller.poll(timeout_ms)
            if not ready:
                return "*"  # Logical timeout

            fd, flag = ready[0]

            # Check for errors first (most likely to indicate connection issues)
            if flag & ERROR_FLAGS:
                if not (flag & READ_FLAGS):
                    raise RuntimeError("Socket POLLHUP")

            if flag & READ_FLAGS:
                # Read the fixed-length header in a loop. TCP is a byte stream: a single recv(slen)
                # can legitimately return fewer than slen bytes (segment boundary inside the header,
                # or a hostile peer dribbling it one byte at a time). Because the header is zero-padded,
                # a short read parses via int() to a WRONG, smaller length and corrupts framing.
                header = bytearray()
                deadline = time.monotonic() + _receive_grace(timeout)
                while len(header) < slen:
                    chunk = sdef.recv(slen - len(header))
                    if not chunk:
                        raise RuntimeError("Socket EOF")
                    header += chunk
                    if len(header) < slen:
                        ready = poller.poll(_remaining(deadline, timeout) * 1000)
                        if not ready:
                            raise RuntimeError("Socket Timeout header")
                        fd, flag = ready[0]
                        if flag & ERROR_FLAGS and not (flag & READ_FLAGS):
                            raise RuntimeError("Socket POLLHUP header")
                        if not (flag & READ_FLAGS):
                            raise RuntimeError(f"Socket Unexpected Error: {flag}")
                data_len = int(bytes(header))
                _validate_data_len(data_len, max_len)
            else:
                raise RuntimeError(f"Socket Unexpected Error: {flag}")

            # Grows with what arrives: the declared length alone must not cost us memory
            result = bytearray()
            deadline = _payload_deadline(data_len, timeout, max_seconds)

            # Receive data in chunks
            while len(result) < data_len:
                ready = poller.poll(_remaining(deadline, timeout) * 1000)
                if not ready:
                    raise RuntimeError("Socket Timeout2")

                fd, flag = ready[0]

                if flag & ERROR_FLAGS and not (flag & READ_FLAGS):
                    raise RuntimeError("Socket POLLHUP2")

                if flag & READ_FLAGS:
                    chunk = sdef.recv(min(data_len - len(result), CHUNK))
                    if not chunk:
                        raise RuntimeError("Socket EOF2")
                    result += chunk
                else:
                    raise RuntimeError(f"Socket Error {flag}")

            # Decode and parse JSON
            return json.loads(result.decode("utf-8"))

        except Exception as e:
            raise RuntimeError(f"Connections: {e}")
        finally:
            # Always unregister, even if an exception occurred
            try:
                poller.unregister(sdef)
            except:
                pass

else:
    def receive(sdef, slen: int = SLEN, timeout: int = LTIMEOUT, max_len: int = MAX_PAYLOAD, max_seconds=None):
        """Receive JSON data with fixed-length header using select (non-Linux)."""
        try:
            sdef.setblocking(1)

            # Wait for header
            ready = select.select([sdef], [], [sdef], timeout)
            if ready[2]:  # Error condition
                raise ConnectionError("Socket in error state")

            if ready[0]:
                # Loop the fixed-length header read: a single recv(slen) may return a short read on a
                # fragmented segment (or a byte-dribbling peer), and the zero-padded header would then
                # parse to a wrong, smaller length and corrupt framing.
                header = bytearray()
                deadline = time.monotonic() + _receive_grace(timeout)
                while len(header) < slen:
                    chunk = sdef.recv(slen - len(header))
                    if not chunk:
                        raise ConnectionError("Connection closed by remote host")
                    header += chunk
                    if len(header) < slen:
                        ready = select.select([sdef], [], [sdef], _remaining(deadline, timeout))
                        if ready[2]:
                            raise ConnectionError("Socket in error state")
                        if not ready[0]:
                            raise ConnectionError("Socket timeout reading header")

                try:
                    data_len = int(bytes(header))
                except ValueError:
                    raise ValueError(f"Invalid header received: {bytes(header)!r}")

                _validate_data_len(data_len, max_len)
            else:
                return "*"  # Logical timeout

            # Grows with what arrives: the declared length alone must not cost us memory
            result = bytearray()
            deadline = _payload_deadline(data_len, timeout, max_seconds)

            # Receive data in chunks
            while len(result) < data_len:
                ready = select.select([sdef], [], [sdef], _remaining(deadline, timeout))
                if ready[2]:  # Error condition
                    raise ConnectionError(f"Socket error while receiving (got {len(result)}/{data_len} bytes)")

                if ready[0]:
                    chunk = sdef.recv(min(data_len - len(result), CHUNK))
                    if not chunk:
                        raise ConnectionError(f"Connection broken (got {len(result)}/{data_len} bytes)")
                    result += chunk
                else:
                    raise TimeoutError(f"Timeout receiving data (got {len(result)}/{data_len} bytes)")

            # Decode and parse JSON
            try:
                decoded = result.decode("utf-8")
                return json.loads(decoded)
            except UnicodeDecodeError as e:
                raise ValueError(f"Failed to decode received data as UTF-8: {e}")
            except json.JSONDecodeError as e:
                raise ValueError(f"Failed to parse JSON: {e}")

        except (ConnectionError, TimeoutError, ValueError):
            # Re-raise these as-is for better error specificity
            raise
        except OSError as e:
            # Socket-related OS errors
            raise ConnectionError(f"Socket error: {e}")
        except Exception as e:
            # Unexpected errors
            raise RuntimeError(f"Unexpected error in receive: {e}")