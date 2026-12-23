# optiexplorer.py — Optipoolware web dashboard
# Modernized: stdlib http.server (no Flask, no Tornado), a small JSON API, and a dark live dashboard.
# Copyright Hclivess, Maccaspacca, vv181 2017-2018; modernization 2026. See LICENSE.
#
# Data sources:
#   * the pool's LMDB store   -> per-miner shares, hashrate, workers, round totals (local pool state,
#                                pool_store.PoolStore, opened read-only beside the running pool).
#   * the NODE's REST API     -> network height/difficulty, hf2 fork status, and the pool address's
#                                coinbase rewards + recent payouts. The explorer never reads the ledger.
#
# Serves:
#   GET /            -> the dashboard HTML (templates/index.html), which fetch()es /api/stats and refreshes.
#   GET /api/stats   -> JSON: { network, miners, round, payouts, pending } for the dashboard / external use.
import json
import logging
import os
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse

# the node's modernized libs from the repo root when run in-repo
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from api_common import BoundedThreadingHTTPServer, HANDLER_TIMEOUT  # noqa: E402
import essentials  # noqa: E402
import options  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pool_store  # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 9080

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
app_log = logging.getLogger("optiexplorer")

# --- config -------------------------------------------------------------------------------------
_cfg = options.Get()
_cfg.read()
NODE_IP = getattr(_cfg, "node_ip", "127.0.0.1")
REST_PORT = int(getattr(_cfg, "rest_api_port", 5659))
REST_BASE = "http://%s:%d/api" % (NODE_IP, REST_PORT)

# pool payout address (only the address is needed here)
try:
    _loaded = essentials.keys_load("privkey.der", "pubkey.der")
    POOL_ADDRESS = _loaded[6]
except Exception:
    POOL_ADDRESS = ""


import tomllib
_pool_cfg = {}
try:
    with open(os.path.join(_HERE, "pool.toml"), "rb") as _f:
        _pool_cfg = tomllib.load(_f)
except Exception:
    pass

M_TIMEOUT = int(_pool_cfg.get("m_timeout", 5))      # minutes; hashrate older than this counts as 0
POOL_FEE = float(_pool_cfg.get("pool_fee", 1))
MIN_PAYOUT = float(_pool_cfg.get("min_payout", 100000))
MINING_IP = str(_pool_cfg.get("mining_ip", NODE_IP))
MINING_PORT = str(_pool_cfg.get("mining_port", 8525))


# --- node REST (cached so the dashboard never hammers the node) ----------------------------------
def _rest(path, timeout=6):
    with urllib.request.urlopen(REST_BASE + path, timeout=timeout) as r:
        return json.load(r)


_CACHE = {"t": 0.0, "data": None}
_CACHE_TTL = 20.0   # seconds


def _network_and_ledger():
    """Network status (height/diff/fork) + the pool's coinbase rewards/payouts, from the NODE REST.
    Cached for _CACHE_TTL so repeated dashboard polls don't re-hit the node. Never scans the ledger."""
    now = time.time()
    if _CACHE["data"] is not None and (now - _CACHE["t"]) < _CACHE_TTL:
        return _CACHE["data"]
    out = {"height": None, "difficulty": None, "network_hashrate": None, "block_time": None,
           "peers": None, "node_version": None, "uptime": None, "mempool": None,
           "fork": {}, "coinbase": [], "payouts": []}
    try:
        st = _rest("/status")
        out["height"] = st.get("blocks") or st.get("block_height")
        out["peers"] = st.get("connections")
        out["node_version"] = st.get("node_version")
        out["uptime"] = st.get("uptime")
    except Exception:
        pass
    try:
        df = _rest("/difficulty")
        out["difficulty"] = df.get("difficulty")
        out["network_hashrate"] = df.get("hashrate")
        out["block_time"] = df.get("block_time") or df.get("time_to_generate")
    except Exception:
        pass
    try:
        out["mempool"] = _rest("/mempool").get("count")
    except Exception:
        pass
    try:
        out["fork"] = _rest("/fork")
    except Exception:
        out["fork"] = {}
    if POOL_ADDRESS:
        try:
            txs = _rest("/address/%s/transactions?limit=200" % POOL_ADDRESS).get("transactions", [])
            for t in txs:
                reward = float(t.get("reward") or 0)
                if reward != 0:   # a block this pool mined (coinbase)
                    out["coinbase"].append({"height": t.get("block_height"), "reward": reward,
                                            "timestamp": t.get("timestamp")})
                # a payout this pool sent; anyone can send the pool a tx that says "pool"
                if t.get("openfield") == "pool" and t.get("address") == POOL_ADDRESS:
                    out["payouts"].append({
                        "recipient": t.get("recipient"), "amount": t.get("amount"),
                        "height": t.get("block_height"),
                        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(float(t.get("timestamp") or 0))),
                    })
        except Exception:
            pass
    _CACHE["data"], _CACHE["t"] = out, now
    return out


# --- pool state from the pool's LMDB store (preserves the original per-miner/hashrate logic) -------
_STORE = {"s": None}


def _pool_records():
    """The current round's share records, read from the pool's store (read-only; None if absent)."""
    if _STORE["s"] is None:
        if not os.path.isdir(pool_store.DEFAULT_PATH):
            return None
        _STORE["s"] = pool_store.PoolStore(pool_store.DEFAULT_PATH, readonly=True)
    return _STORE["s"].all_shares()


def _miners_and_round():
    out = {"miners": [], "shares_total": 0, "pool_hashrate_khs": 0, "workers": 0, "block_threshold": time.time()}
    try:
        records = _pool_records()
    except Exception:
        return out
    if not records:
        return out

    by_addr = {}
    for r in records:
        by_addr.setdefault(r["address"], []).append(r)
    unpaid_sums = pool_store.unpaid_sum_by_address(records)

    total_hash = 0
    worker_count = 0
    unpaid_shares = []
    first_ts = []
    now = time.time()

    for x, rows in by_addr.items():
        if x not in unpaid_sums:
            continue
        shares_sum = unpaid_sums[x]
        unpaid_shares.append((x, shares_sum))

        rows = sorted(rows, key=lambda r: float(r["timestamp"]))
        first_ts.append(float(rows[0]["timestamp"]))
        last_worker = rows[-1].get("subname")

        # per-worker latest rate/count, zeroed if older than M_TIMEOUT minutes
        latest = {}
        for r in rows:                                  # ascending -> the last one per name wins
            latest[r.get("name")] = r
        mrate = wcount = 0
        last_age = 1e9
        for r in latest.values():
            age_min = (now - float(r["timestamp"])) / 60
            last_age = min(last_age, age_min)
            if age_min < M_TIMEOUT:
                mrate += int(float(r.get("rate") or 0))
                wcount += int(float(r.get("workers") or 0))
        total_hash += mrate
        worker_count += wcount

        if last_age < 30:   # active miner
            out["miners"].append({"address": x, "shares": shares_sum, "hashrate_khs": mrate,
                                  "last_worker": last_worker, "workers": wcount})

    out["shares_total"] = sum(v for _, v in unpaid_shares)
    out["pool_hashrate_khs"] = total_hash
    out["workers"] = worker_count
    out["block_threshold"] = min(first_ts) if first_ts else now
    out["_unpaid"] = unpaid_shares
    return out


def build_stats():
    pool = _miners_and_round()
    net = _network_and_ledger()

    # this round's reward = pool coinbase rewards since the oldest unpaid share
    bt = pool["block_threshold"]
    now = time.time()
    cb = sorted(net["coinbase"], key=lambda c: float(c.get("timestamp") or 0), reverse=True)
    round_reward = sum(c["reward"] for c in cb if c.get("timestamp") and float(c["timestamp"]) >= bt)
    blocks_round = sum(1 for c in cb if c.get("timestamp") and float(c["timestamp"]) >= bt)
    shares_total = pool["shares_total"] or 0
    rps = (round_reward / shares_total) if shares_total else 0

    last_block = None
    if cb:
        c0 = cb[0]
        last_block = {"height": c0.get("height"), "reward": c0.get("reward"),
                      "age_min": round((now - float(c0["timestamp"])) / 60, 1) if c0.get("timestamp") else None}
    block_reward = cb[0].get("reward") if cb else None
    mined_total = round(sum(c["reward"] for c in net["coinbase"]), 8)
    paid_total = round(sum(float(p.get("amount") or 0) for p in net["payouts"]), 8)

    miners = []
    for m in pool["miners"]:
        m = dict(m)
        m["share_pct"] = round(m["shares"] / shares_total * 100, 1) if shares_total else 0
        miners.append(m)

    pending = []
    if round_reward > 0:
        for addr, sv in pool.get("_unpaid", []):
            pending.append({"address": addr, "reward": "%.8f" % (sv * rps)})

    fork = net.get("fork") or {}
    return {
        "network": {
            "height": net["height"], "difficulty": net["difficulty"],
            "network_hashrate": net.get("network_hashrate"), "block_time": net.get("block_time"),
            "peers": net.get("peers"), "mempool": net.get("mempool"),
            "node_version": net.get("node_version"), "uptime": net.get("uptime"),
            "fork_height": fork.get("fork_height"), "fork_active": fork.get("active"),
            "fork_locked_in": fork.get("locked_in"),
            "blocks_to_fork": (int(fork["fork_height"]) - int(net["height"]))
                              if fork.get("fork_height") and net.get("height") else None,
            "pow": "blake2b" if fork.get("active") else "sha224",
        },
        "pool": {
            "address": POOL_ADDRESS, "fee": POOL_FEE, "min_payout": MIN_PAYOUT,
            "mining_ip": MINING_IP, "mining_port": MINING_PORT,
            "hashrate_mhs": round(pool["pool_hashrate_khs"] / 1000.0, 3),
            "miners": len(pool["miners"]), "workers": pool["workers"],
            "shares_round": shares_total, "blocks_round": blocks_round,
            "round_reward": round(round_reward, 8), "reward_per_share": "%.8f" % rps,
            "round_age_min": round((now - bt) / 60, 1),
            "last_block": last_block, "block_reward": block_reward,
            "mined_total": mined_total, "paid_total": paid_total,
        },
        "miners": miners,
        "payouts": net["payouts"][:80],
        "pending": pending,
        "generated": int(now),
    }


# --- stdlib HTTP server (mirrors node rest_api.BismuthRESTServer pattern) -------------------------
def _make_handler():
    index_html = open(os.path.join(_HERE, "templates", "index.html"), "rb").read()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = HANDLER_TIMEOUT                 # a silent client does not keep its thread

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            try:
                if not parts:
                    self._send(200, index_html, "text/html; charset=utf-8")
                elif parts == ["api", "stats"]:
                    self._send(200, json.dumps(build_stats()), "application/json")
                else:
                    self._send(404, json.dumps({"error": "not found"}), "application/json")
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}), "application/json")

    return Handler


if __name__ == "__main__":
    httpd = BoundedThreadingHTTPServer(("0.0.0.0", PORT), _make_handler())
    app_log.info("Optipool explorer on http://0.0.0.0:%d  (node REST %s, pool %s)" % (PORT, REST_BASE, POOL_ADDRESS[:16]))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        app_log.info("Shutting down")
        httpd.shutdown()
