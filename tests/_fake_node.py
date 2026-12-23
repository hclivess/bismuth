"""A tiny in-memory stand-in for the node's REST API, for the pool and GPU-miner tests: it serves the read
endpoints they use and judges POST /block with the real consensus functions (work hash, Heavy3, timestamp)."""
import json
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import bismuth_serialize
import block_limits
import mining_heavy3 as mh

GENESIS_TS = 1700000000


def mempool_row(i, sender="c" * 56, amount="1.00000000", ts="1700000001.00", openfield=""):
    return {"timestamp": ts, "address": sender, "recipient": "d" * 56, "amount": amount,
            "signature": "sig%d" % i, "public_key": "pub", "operation": "0", "openfield": openfield}


class FakeNode:
    def __init__(self, fork_height=None, height=10, diff=1, tip_hash="ab" * 28, paging=False):
        self.fork_height, self.diff, self.paging = fork_height, diff, paging
        self.computing = False
        self.height, self.tip_hash = height, tip_hash
        self.tip_txs = [{"timestamp": "%d.00" % GENESIS_TS, "signature": "x", "address": "e" * 56, "reward": 1}]
        self.mempool = []
        self.rows = []              # address history of the pool, newest first
        self.chain = {}             # height -> [tx dict] for /blocks/range
        self.confirmed = {}         # signature -> height, for /transaction/{signature}
        self.gets, self.posts, self.accepted = [], [], []

    # -- reads
    def get(self, path, timeout=10):
        self.gets.append(path)
        u = urlparse(path)
        p, q = u.path, parse_qs(u.query)
        if p == "/status":
            return {"blocks": self.height, "last_block_hash": self.tip_hash}
        if p.startswith("/block/height/"):
            h = int(p.rsplit("/", 1)[1])
            if h != self.height and h in self.chain:
                return {"transactions": self.chain[h]}
            return {"transactions": [dict(t, block_hash=self.tip_hash) for t in self.tip_txs]}
        if p.startswith("/transaction/"):
            sig = unquote(p[len("/transaction/"):])
            if sig in self.confirmed:
                return {"signature": sig, "block_height": self.confirmed[sig]}
        if p == "/difficulty":
            return {"difficulty": self.diff, "block_height": self.height}
        if p == "/fork":
            return {"tip": self.height, "status": "computing"} if self.computing else \
                {"tip": self.height, "fork_height": self.fork_height}
        if p == "/mempool":
            return {"transactions": list(self.mempool)}
        if p == "/fee":
            return {"base_fee": 0.01}
        if p.startswith("/address/"):
            limit, off = min(500, int(q["limit"][0])), int(q["offset"][0]) if self.paging else 0
            r = {"transactions": self.rows[off:off + limit]}
            return dict(r, offset=off) if self.paging else r
        if p.startswith("/blocks/range/"):
            lo, hi = map(int, p.split("/")[-2:])
            return {"blocks": [{"block_height": h, "transactions": self.chain[h]}
                               for h in range(lo, hi + 1) if h in self.chain]}
        raise urllib.error.HTTPError(path, 404, "not found", None, None)

    # -- writes
    def new_tip(self, tip_hash, ts=None, txs=()):
        self.height, self.tip_hash = self.height + 1, tip_hash
        ts = ts or "%.2f" % (float(self.tip_txs[-1]["timestamp"]) + 1)
        self.tip_txs = [dict(zip(("timestamp", "address", "recipient", "amount", "signature"), t)) for t in txs] + \
            [{"timestamp": ts, "signature": "cb%d" % self.height, "address": "e" * 56}]

    def post(self, path, body, timeout=15):
        self.posts.append((path, body))
        if path != "/block":
            return {"result": ["Success"], "txids": ["t"]}
        try:
            [block] = body["block"]
            block = [tuple(t) for t in block]
            self._check(block)
        except (ValueError, AssertionError) as e:
            return {"accepted": False, "reason": "%s" % e}
        self.accepted.append(block)
        self.new_tip(bismuth_serialize.block_hash_at(self.height + 1, self.fork_height, block, self.tip_hash),
                     ts=block[-1][0], txs=block[:-1])
        return {"accepted": True, "block_height": self.height, "block_hash": self.tip_hash}

    def _check(self, block):
        coinbase = block[-1]
        if any(t[0] == "bad" or t[7] == "poison" for t in block):
            raise ValueError("bad tx")
        if float(coinbase[0]) <= float(self.tip_txs[-1]["timestamp"]):
            raise ValueError("block is not newer than its parent")
        post = self.fork_height is not None and self.height + 1 >= self.fork_height
        if post:
            block_limits.check(block)
            work, nonce = bismuth_serialize.mining_hash_v2(block, self.tip_hash), coinbase[4]
        else:
            assert len(coinbase[4]) > 56 and coinbase[6] == "0", "pre-fork coinbase must be signed"
            work, nonce = self.tip_hash, coinbase[7]
        if mh.diffme_heavy3(coinbase[1], nonce, work, new_pow=post, pattern=self.tip_hash) < \
                mh.required_difficulty(self.diff, coinbase[0], self.tip_txs[-1]["timestamp"]):
            raise ValueError("difficulty too low")

    # -- over HTTP
    def serve(self):
        """Serve under /api on a free port; returns (server, port)."""
        node = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _reply(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                try:
                    self._reply(200, node.get(self.path[len("/api"):]))
                except urllib.error.HTTPError as e:
                    self._reply(e.code, {"error": str(e)})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self._reply(200, node.post(self.path[len("/api"):], body))

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, srv.server_address[1]
