"""Previous block hashes for the GPU kernel tests."""
_CODES = [format(ord(c), "08b") for c in "0123456789abcdef"]


def off_boundary(pattern, bits=8):
    """Can the first ``bits`` bits of ``pattern`` (hex characters as 8-bit ASCII, mining_heavy3.bin_convert) occur in a
    string of hex characters anywhere but at the start of a character? Consensus counts such a match; the GPU
    kernels compare whole characters and skip it (poolclient.prefilter)."""
    want = "".join(format(ord(c), "08b") for c in pattern)[:bits]
    for shift in range(1, 8):
        head, rest = want[:8 - shift], want[8 - shift:]
        if any(c.endswith(head) for c in _CODES) and \
                all(any(c.startswith(rest[i:i + 8]) for c in _CODES) for i in range(0, len(rest), 8)):
            return True
    return False


def draw_hash(rnd, length):
    """A random hash without such matches: for it the kernels and consensus agree exactly from 8 bits up."""
    while True:
        h = "%0*x" % (length, rnd.getrandbits(4 * length))
        if not off_boundary(h):
            return h
