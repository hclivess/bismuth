"""
Bitcoin-compatible JSON-RPC adapter (doc/17) — maps the ``bitcoind`` methods that have a faithful
Bismuth backing onto the live node so standard tooling (exchanges, explorers, watch-only wallets) can
integrate without bespoke code. Behind the ``rpc_bitcoin`` flag (default off, port 8332 like bitcoind).

SCOPE — this is a *maximal faithful adapter*, not a full bitcoind, and the ceiling is architectural, not
effort (see doc/17 §gap-analysis). Bismuth is an account model with blake2b PoW and no contract VM; it has
no UTXO set, no Merkle tree, no Script, no PSBT, and no server-side keystore. So the whole UTXO family
(gettxout/listunspent/scantxoutset/fund/lock*), the proof family (gettxoutproof), Script/PSBT, and almost
the entire Wallet category are *impossible* and intentionally absent — calling them returns a clear
"-32601 unsupported by the Bismuth adapter (<reason>)". What IS provided, faithfully where semantics map
and with a documented caveat where they diverge:
  * chain/header reads (height/hash/blocks/headers/chaininfo/chaintips/difficulty)   -> block_store (LMDB)
  * mempool reads (info/raw/entry)                                                   -> mempool.MEMPOOL
  * mining queries + the gated submit path (getmininginfo/getnetworkhashps/submitblock)
  * network/peer reads (connectioncount/networkinfo/peerinfo/nodeaddresses)          -> node.peers
  * raw-tx read + the gated write path (getrawtransaction/sendrawtransaction)        -> ledger txid indexes + mempool.merge
  * address-scoped balance/tx reads (getbalance/getbalances/getreceivedbyaddress/gettransaction)
  * util/control (estimatesmartfee/validateaddress/uptime/help)
  * testmempoolaccept: a real, READ-ONLY mempool admission dry run (api_common.probe_transactions)

CAVEATS that matter for integrators: 'difficulty' is Bismuth's leading-bit metric, NOT a difficulty-1
multiple; blocks have no bits/merkleroot/chainwork/vsize; the mempool is keyed by SIGNATURE not a separate
txid pre-fork (post-hf2 the content txid); fees are a deterministic FLOOR, not a market; and sendrawtransaction takes a Bismuth-format signed
8-field tuple (a JSON array), NOT Bitcoin raw hex (different tx model, no UTXO to spend).

Every read goes to the node's ONE LMDB ledger (``node.ledger``, a ``block_store.BlockStore``): heights,
hashes, the content-txid index and the signature-prefix index are all O(log n) seeks — never a scan of the
chain. Write paths enforce the same access/sync guards as the socket protocol (api_common). Deps: stdlib +
api_common/dbhandler/essentials/mempool (same as rest_api.py).
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler

import amounts
import api_common
import dbhandler
import essentials
import mempool as mp

__version__ = "0.2.0"


class _RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# Methods that are architecturally impossible over Bismuth (no UTXO / Script / PSBT / Merkle / keystore).
# Listed explicitly so the adapter answers with an honest, specific reason rather than a bare "not found".
_UNSUPPORTED = {
    "gettxout": "no UTXO set (account model)",
    "gettxoutsetinfo": "no UTXO set (account model)",
    "scantxoutset": "no UTXO set (account model)",
    "listunspent": "no UTXO set (account model)",
    "gettxoutproof": "Bismuth blocks carry no per-tx Merkle branch today (txids are content hashes; no inclusion-proof structure yet)",
    "verifytxoutproof": "no per-tx Merkle branch today (no inclusion-proof structure yet)",
    "decodescript": "no Bitcoin Script",
    "decoderawtransaction": "Bismuth txs are not Bitcoin raw hex",
    "createrawtransaction": "Bismuth txs are not Bitcoin raw hex (build+sign client-side, then sendrawtransaction)",
    "signrawtransactionwithkey": "no Bitcoin Script signer (sign client-side)",
    "getblocktemplate": "memory-hard bit-substring PoW is not Bitcoin-interoperable (use submitblock with a Bismuth-mined block)",
    "fundrawtransaction": "no UTXO set / PSBT",
    "getnewaddress": "keyless node — no server-side wallet (generate keys client-side)",
    "sendtoaddress": "keyless node — build+sign client-side, then sendrawtransaction",
    "importprivkey": "keyless node — no server-side wallet",
    "dumpprivkey": "keyless node — no server-side wallet",
    "getzmqnotifications": "no ZMQ",
}


def _make_handler(node):

    fh = lambda: getattr(node, "fork_height", None)

    def _ledger():
        bs = getattr(node, "ledger", None)
        return bs if bs is not None else getattr(node, "block_store", None)

    def _tip():
        t = _ledger().tip()
        return int(t) if t is not None else int(getattr(node, "hdd_block", 0) or 0)

    def _rows_for_height(db, height):
        """Typed 12-field ledger rows for a height, or None if the height is absent."""
        return _ledger().get_block(int(height))

    def _hash_for_height(db, height):
        return _ledger().block_hash(int(height))

    def _height_for_hash(db, block_hash):
        try:
            return _ledger().height_by_hash(block_hash)
        except Exception:
            return None

    def _mempool_txid(row):
        # canonical id of a pending 8-field wire tuple (post-hf2 content txid, else signature[:56])
        return api_common.mempool_txid(node, row)

    def _tx_by_id(db, txid):
        """Resolve a tx by its canonical id (post-hf2 content txid via the txid index, else a >=4-char
        signature prefix) to its formatted dict, or None."""
        row = api_common.find_tx_row(_ledger(), txid, fh(), min_prefix=4)
        if row is None and isinstance(txid, str) and txid.startswith("0x"):   # a base64 id may start with "0x" too
            row = api_common.find_tx_row(_ledger(), txid[2:], fh(), min_prefix=4)
        return essentials.format_raw_tx(row, fh()) if row is not None else None

    def _host(peer):
        """The host of a connection-pool entry ("host:port"); an IPv6 address without a port is left alone."""
        host, _sep, port = str(peer).rpartition(":")
        return host if host and port.isdigit() and ":" not in host else str(peer)

    def _base_fee():
        bf = getattr(node, "base_fee", None)
        return float(bf) if bf is not None else float(essentials.BASE_FEE)

    def _chain_name():
        return "main" if node.is_mainnet else ("test" if node.is_testnet else "regtest")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = api_common.HANDLER_TIMEOUT   # per-socket-op idle timeout (slowloris guard)

        def log_message(self, *a):
            pass  # quiet

        def _db(self):
            return dbhandler.DbHandler.for_node(node)

        def _peer_ip(self):
            return self.client_address[0] if self.client_address else "127.0.0.1"

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                length = -1
            # body cap: submitblock carries a whole mined block, so the block-sized transport cap applies
            if length < 0 or length > api_common.MAX_BLOCK_BODY:
                self.close_connection = True
                return self._send({"result": None, "error": {"code": -32600, "message": "request body too large"},
                                   "id": None})
            try:
                req = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, RecursionError):
                return self._send({"result": None, "error": {"code": -32700, "message": "parse error"},
                                   "id": None})
            # JSON-RPC batch: an array of calls -> an array of responses (bitcoind supports this). An empty
            # or over-sized batch is ONE Invalid Request error (JSON-RPC 2.0 §6; size cap = DoS bound).
            if isinstance(req, list):
                if not req or len(req) > api_common.MAX_RPC_BATCH:
                    return self._send({"result": None, "id": None, "error": {
                        "code": -32600, "message": "invalid request: batch must hold 1..%d calls"
                                                   % api_common.MAX_RPC_BATCH}})
                return self._send([self._one(r) for r in req])
            self._send(self._one(req))

        def _one(self, req):
            rid = req.get("id") if isinstance(req, dict) else None
            if not isinstance(req, dict) or not isinstance(req.get("method"), str):
                return {"result": None, "error": {"code": -32600, "message": "invalid request"}, "id": rid}
            db = None
            try:
                method = req.get("method")
                params = req.get("params") or []
                if method in _UNSUPPORTED:
                    raise _RpcError(-32601, "%s unsupported by the Bismuth adapter (%s)"
                                    % (method, _UNSUPPORTED[method]))
                db = self._db()
                result = self._dispatch(db, method, params)
                return {"result": result, "error": None, "id": rid}
            except _RpcError as e:
                return {"result": None, "error": {"code": e.code, "message": e.message}, "id": rid}
            except Exception as e:
                return {"result": None, "error": {"code": -32603, "message": str(e)}, "id": rid}
            finally:
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        pass

        def _send(self, obj):
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        # --- bitcoind method map -------------------------------------------
        def _dispatch(self, db, method, params):
            fn = getattr(self, "rpc_" + method, None) if method else None
            if fn is None:
                raise _RpcError(-32601, "method not found: %s" % method)
            return fn(db, params)

        # ---- chain ----
        def rpc_getblockcount(self, db, p):
            return _tip()

        def rpc_getbestblockhash(self, db, p):
            return _hash_for_height(db, _tip()) or node.last_block_hash

        def rpc_getconnectioncount(self, db, p):
            return len(getattr(node.peers, "connection_pool", []) or [])

        def rpc_getdifficulty(self, db, p):
            d = getattr(node, "difficulty", None)
            return float(d[0]) if d else 0.0

        def rpc_getblockhash(self, db, p):
            height = int(p[0])
            bh = _hash_for_height(db, height)
            if bh is None:
                raise _RpcError(-8, "block height out of range")
            return bh

        def rpc_getblock(self, db, p):
            # getblock(hash[, verbosity]); verbosity 0 unsupported (no raw serialization here), 1 = header+txids.
            block_hash = p[0]
            height = _height_for_hash(db, block_hash)
            if height is None:
                raise _RpcError(-5, "block not found")
            rows = _rows_for_height(db, height)
            if not rows:
                raise _RpcError(-5, "block not found")
            _fh = fh()
            txids = [essentials.format_raw_tx(r, _fh).get("txid") for r in rows]
            tip = _tip()
            return {"hash": block_hash, "confirmations": tip - int(height) + 1, "height": int(height),
                    "time": rows[0][1], "mediantime": rows[0][1], "nTx": len(rows), "tx": txids,
                    "previousblockhash": _hash_for_height(db, int(height) - 1),
                    "nextblockhash": _hash_for_height(db, int(height) + 1)}

        def rpc_getblockheader(self, db, p):
            # getblockheader(hash[, verbose]); synthesized from neighbouring hashes + the block's tx rows.
            block_hash = p[0]
            height = _height_for_hash(db, block_hash)
            if height is None:
                raise _RpcError(-5, "block not found")
            rows = _rows_for_height(db, height)
            tip = _tip()
            return {"hash": block_hash, "confirmations": tip - int(height) + 1, "height": int(height),
                    "time": rows[0][1] if rows else None, "nTx": len(rows or []),
                    "previousblockhash": _hash_for_height(db, int(height) - 1),
                    "nextblockhash": _hash_for_height(db, int(height) + 1)}

        def rpc_getblockchaininfo(self, db, p):
            d = getattr(node, "difficulty", None)
            return {"chain": _chain_name(), "blocks": _tip(), "headers": _tip(),
                    "bestblockhash": _hash_for_height(db, _tip()) or node.last_block_hash,
                    "difficulty": float(d[0]) if d else 0.0,
                    "pruned": False}

        def rpc_getchaintips(self, db, p):
            tip = _tip()
            return [{"height": tip, "hash": _hash_for_height(db, tip) or node.last_block_hash,
                     "branchlen": 0, "status": "active"}]

        def rpc_getdeploymentinfo(self, db, p):
            _fh = fh()
            tip = _tip()
            active = _fh is not None and tip >= int(_fh)
            return {"deployments": {"hf2": {"type": "buried", "height": _fh,
                                            "active": bool(active)}}}

        # ---- mempool ----
        def rpc_getmempoolinfo(self, db, p):
            count, oflen = 0, 0
            if mp.MEMPOOL is not None:
                st = mp.MEMPOOL.status()
                count = st[0] if st else 0
                try:
                    oflen = int((mp.MEMPOOL.size() or 0) * 1_000_000)
                except Exception:
                    oflen = 0
            return {"loaded": True, "size": int(count), "bytes": int(oflen),
                    "mempoolminfee": _base_fee(), "minrelaytxfee": _base_fee()}

        def rpc_getrawmempool(self, db, p):
            verbose = bool(p[0]) if p else False
            if mp.MEMPOOL is None:
                return {} if verbose else []
            rows = mp.MEMPOOL.wire_transactions() or []
            # rows: timestamp,address,recipient,amount,signature,public_key,operation,openfield. POST-HF2
            # the mempool identity is the content-hash txid, not the signature slice.
            ids = [_mempool_txid(r) for r in rows]
            if not verbose:
                return ids
            out = {}
            for r in rows:
                out[_mempool_txid(r)] = {"time": r[0], "address": r[1], "recipient": r[2], "amount": str(r[3]),
                                         "operation": r[6]}
            return out

        def rpc_getmempoolentry(self, db, p):
            sig = p[0]
            if mp.MEMPOOL is None:
                raise _RpcError(-5, "transaction not in mempool")
            sig = str(sig)
            row = None
            for r in mp.MEMPOOL.wire_transactions():
                if (len(sig) >= 4 and str(r[4]).startswith(sig)) or _mempool_txid(r) == sig:
                    row = r
                    break
            if not row:
                raise _RpcError(-5, "transaction not in mempool")
            return {"time": row[0], "address": row[1], "recipient": row[2], "amount": str(row[3]),
                    "operation": row[6],
                    # exact 8-dp string (a Decimal is not JSON-serialisable: it crashed the reply), at the
                    # node's live base fee like estimatesmartfee / mempoolminfee, for the next block
                    "fees": {"base": str(essentials.fee_calculate(
                        str(row[7]), str(row[6]), block=int(getattr(node, "last_block", 0) or 0) + 1,
                        base_fee=getattr(node, "base_fee", None), fork_height=getattr(node, "fork_height", None)))}}

        # ---- mining ----
        def rpc_getmininginfo(self, db, p):
            d = getattr(node, "difficulty", None)
            count = mp.MEMPOOL.status()[0] if mp.MEMPOOL is not None else 0
            return {"blocks": _tip(), "difficulty": float(d[0]) if d else 0.0,
                    "networkhashps": float(d[5]) if d and len(d) > 5 else 0.0,
                    "pooledtx": int(count), "chain": _chain_name()}

        def rpc_getnetworkhashps(self, db, p):
            d = getattr(node, "difficulty", None)
            return float(d[5]) if d and len(d) > 5 else 0.0

        def _guard(self, check):
            try:
                check(node, self._peer_ip())
            except api_common.SubmitRefused as e:
                raise _RpcError(-1, str(e))

        def rpc_submitblock(self, db, p):
            # submitblock(hexdata) in bitcoind; here p[0] is a Bismuth mined block (a list of tx arrays incl.
            # the coinbase) — exactly the socket 'block' payload. Routed through the same digest path as
            # rest_api._submit_block, with the same guards (api_common.check_block_submit). Gated by
            # rest_api_write (the node-wide write flag).
            if not getattr(node, "rest_api_write", False):
                raise _RpcError(-1, "block submission disabled (set rest_api_write=True)")
            segments = p[0]
            if not (isinstance(segments, list) and segments):
                raise _RpcError(-22, "block decode failed: provide the mined block as a list of tx arrays")
            peer_ip = self._peer_ip()
            self._guard(api_common.check_block_submit)
            from digest import digest_block
            try:
                block_hash = digest_block(node, segments, None, peer_ip, db)
            except ValueError as e:
                return str(e)   # bitcoind returns a reject-reason string (or null on accept)
            if block_hash is None:      # digest_block skips when another digest holds the lock
                return "node is digesting another block; retry"
            return None

        # ---- network ----
        def rpc_getnetworkinfo(self, db, p):
            return {"version": getattr(node, "app_version", ""), "subversion": "/Bismuth/",
                    "protocolversion": getattr(node, "version", ""),
                    "connections": len(getattr(node.peers, "connection_pool", []) or []),
                    "networkactive": bool(getattr(node, "accept_peers", True)),
                    "relayfee": _base_fee()}

        def rpc_getpeerinfo(self, db, p):
            pool = getattr(node.peers, "connection_pool", []) or []
            opinions = dict(getattr(node.peers, "peer_opinion_dict", {}) or {})
            out = []
            for ip in pool:
                out.append({"addr": ip, "inbound": False,
                            "startingheight": int(opinions.get(_host(ip), 0) or 0),
                            "subver": "/Bismuth/"})
            return out

        def rpc_getnodeaddresses(self, db, p):
            # bitcoind: count defaults to 1; 0 returns all known addresses
            known = list((getattr(node.peers, "peer_dict", {}) or {}).keys())
            count = int(p[0]) if p else 1
            if count < 0:
                raise _RpcError(-8, "Address count out of range")
            return [{"address": ip, "port": getattr(node, "port", 0)} for ip in (known[:count] if count else known)]

        def rpc_getaddednodeinfo(self, db, p):
            known = list((getattr(node.peers, "peer_dict", {}) or {}).keys())
            connected = {_host(ip) for ip in (getattr(node.peers, "connection_pool", []) or [])}
            return [{"addednode": ip, "connected": ip in connected} for ip in known]

        # ---- raw tx ----
        def rpc_getrawtransaction(self, db, p):
            txid = p[0]
            tx = _tx_by_id(db, txid)
            if tx is None:
                raise _RpcError(-5, "no such transaction")
            return {"txid": tx.get("txid"), "blockheight": tx.get("block_height"),
                    "blockhash": tx.get("block_hash"), "time": tx.get("timestamp"),
                    "from": tx.get("address"), "to": tx.get("recipient"),
                    "amount": str(tx.get("amount")), "operation": tx.get("operation"),
                    "openfield": tx.get("openfield"), "fee": str(tx.get("fee"))}

        def rpc_gettransaction(self, db, p):
            return self.rpc_getrawtransaction(db, p)

        def rpc_sendrawtransaction(self, db, p):
            # Bismuth-format signed tx (an 8-field array), NOT Bitcoin raw hex. Routed through the identical
            # mempool.merge admission path as rest_api._submit_transaction (no check bypassed). Gated by write.
            if not getattr(node, "rest_api_write", False):
                raise _RpcError(-1, "tx submission disabled (set rest_api_write=True)")
            tx = p[0]
            if not (isinstance(tx, list) and len(tx) == 8):
                raise _RpcError(-22, "TX decode failed: expected a Bismuth 8-field signed tx array "
                                     "[timestamp,sender,recipient,amount,signature,public_key,operation,openfield]")
            if mp.MEMPOOL is None:
                raise _RpcError(-1, "mempool not ready")
            peer_ip = self._peer_ip()
            self._guard(api_common.check_tx_submit)    # same 'mpinsert' access gate as the socket path
            txs = [[str(f) for f in tx]]
            result = mp.MEMPOOL.merge(txs, peer_ip, db, False, True)
            joined = " ".join(str(x) for x in (result or []))
            if "Success" not in joined:
                raise _RpcError(-26, "tx rejected: %s" % joined)
            return _mempool_txid(tx)   # POST-HF2 content txid; pre-fork the signature slice

        def rpc_testmempoolaccept(self, db, p):
            # READ-ONLY admission dry run: the REAL mempool.merge validation (format, time window, signature,
            # duplicate, balance incl. pending debits, fee) against a throwaway copy of the pool — nothing is
            # inserted. Txs are probed in order as a package (later ones see earlier ones' debits).
            if not p:
                raise _RpcError(-8, "expected an array of Bismuth 8-field signed tx arrays")
            txs = p[0] if (isinstance(p[0], list) and p[0] and isinstance(p[0][0], list)) else [p[0]]
            if mp.MEMPOOL is None:
                raise _RpcError(-1, "mempool not ready")
            out, probe = [], []
            for tx in txs:
                if not (isinstance(tx, list) and len(tx) == 8
                        and all(isinstance(f, (str, int, float)) for f in tx)):
                    out.append({"txid": None, "allowed": False,
                                "reject-reason": "not a Bismuth 8-field signed tx array"})
                else:
                    out.append(None)
                    probe.append(tx)
            verdicts = iter(api_common.probe_transactions(node, probe, self._peer_ip(), db) if probe else [])
            for i, tx in enumerate(txs):
                if out[i] is None:
                    ok, reason = next(verdicts)
                    out[i] = {"txid": _mempool_txid([str(f) for f in tx]), "allowed": ok, "reject-reason": reason}
            return out

        # ---- util ----
        def rpc_estimatesmartfee(self, db, p):
            return {"feerate": _base_fee(), "blocks": int(p[0]) if p else 1}

        def rpc_validateaddress(self, db, p):
            addr = p[0]
            valid = bool(essentials.address_validate(addr)) if hasattr(essentials, "address_validate") \
                else (isinstance(addr, str) and len(addr) == 56 and all(c in "0123456789abcdef" for c in addr))
            return {"isvalid": valid, "address": addr if valid else None}

        # ---- balance / address reads ----
        def rpc_getbalance(self, db, p):
            address = p[0]
            return str(db.store.balance(address))

        def rpc_getreceivedbyaddress(self, db, p):
            credit, rewards, _debit, _fees = db.store.balance_parts(p[0])
            return amounts.from_units(credit + rewards)

        def rpc_getbalances(self, db, p):
            address = p[0]
            confirmed = db.store.balance(address)
            pending = self._mempool_credit(address)
            return {"mine": {"trusted": str(confirmed), "untrusted_pending": str(pending)}}

        def rpc_getunconfirmedbalance(self, db, p):
            return str(self._mempool_credit(p[0]))

        def _mempool_credit(self, address):
            # exact (integer units -> 8-dp string), no float drift
            if mp.MEMPOOL is None:
                return amounts.from_units(0)
            rows = [r for r in mp.MEMPOOL.by_address(address, valid_only=False) if r[2] == address]
            try:
                return amounts.from_units(sum(amounts.to_units(r[3]) for r in rows))
            except Exception:
                return amounts.from_units(0)

        # ---- control ----
        def rpc_uptime(self, db, p):
            return int(time.time() - getattr(node, "startup_time", time.time()))

        def rpc_help(self, db, p):
            methods = sorted(name[4:] for name in dir(self) if name.startswith("rpc_"))
            return {"supported": methods,
                    "unsupported": {m: r for m, r in _UNSUPPORTED.items()},
                    "note": "Maximal faithful bitcoind adapter over Bismuth (account model, no UTXO/Script/PSBT)."}

    return Handler


class BitcoinRPCServer:
    def __init__(self, node, port=8332):
        self.node = node
        self.port = port
        self._httpd = None
        self._thread = None

    def start(self):
        # bind localhost only: read-mostly but UNAUTHENTICATED (and the two write paths are additionally
        # gated by rest_api_write), so expose deliberately via a reverse proxy (like the REST API behind
        # nginx), never straight to the internet (DoS / info-exposure).
        self._httpd = api_common.make_server(self.node, ("127.0.0.1", self.port), _make_handler(self.node),
                                             prefix="rpc_bitcoin")
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        self.node.logger.app_log.warning("Status: Bitcoin-compatible JSON-RPC on port %s" % self.port)

    def stop(self):
        if self._httpd is not None:
            self._httpd.shutdown()
