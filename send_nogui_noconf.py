"""
Send a transaction from the console with no confirmation prompt (unattended / automated use).

Signs locally with the in-tree wallet helpers (``essentials.sign_rsa`` over the frozen signing buffer — the
private key never leaves this process) and submits to a running node:

  * over REST ``POST /api/transaction`` when the node advertises ``rest_api_write`` (the post-hf2 path), else
  * over the legacy socket ``mpinsert`` command (in-tree ``connections``).

Positional arguments (kept compatible with send_csv.py):

    amount recipient [operation] [openfield] [wallet] [confirm]

Options: --fee overrides the fee used for the local balance check (default: the node's live base fee from
``GET /api/fee`` + the size and operation surcharges of the next block, falling back to the static base fee), --host,
--rest-port, --socket-port, --transport {auto,rest,socket}.

Exit status: 0 only when the node answered "Success" (tx accepted into its mempool), 1 otherwise — so
batch callers (send_csv.py) can count real sends.
"""

import argparse
import json
import socket
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

import block_limits
import connections
import essentials
import options
from fork import is_post_fork
from polysign.signerfactory import SignerFactory
from wallet_helpers import amount_str


def default_ports(config):
    """(socket_port, rest_port) for the configured network."""
    if "regnet" in config.version:
        return 3030, int(getattr(config, "rest_api_port", 3031) or 3031)
    if "testnet" in config.version:
        return 2829, int(getattr(config, "rest_api_port", 5659) or 5659)
    return int(getattr(config, "port", 5658) or 5658), int(getattr(config, "rest_api_port", 5659) or 5659)


class Node:
    """Minimal client: REST when available (and writable for submission), socket otherwise."""

    def __init__(self, host, socket_port, rest_port, transport="auto"):
        self.host = host
        self.socket_port = int(socket_port)
        self.api = "http://%s:%d/api" % (host, int(rest_port))
        self.transport = transport
        self.caps = None
        if transport in ("auto", "rest"):
            try:
                self.caps = self._get("/capabilities")
            except Exception as e:
                if transport == "rest":
                    raise RuntimeError("REST API unreachable at %s: %s" % (self.api, e))

    # --- transports ---
    def _get(self, path):
        with urllib.request.urlopen(self.api + path, timeout=15) as r:
            return json.loads(r.read(8_000_000).decode("utf-8"))

    def _post(self, path, body):
        req = urllib.request.Request(self.api + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read(8_000_000).decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read(1_000_000).decode("utf-8"))
            except Exception:
                return {"error": "http_%d" % e.code}

    def _socket(self, command, arg):
        s = socket.create_connection((self.host, self.socket_port), timeout=30)
        try:
            connections.send(s, command)
            connections.send(s, arg)
            return connections.receive(s)
        finally:
            s.close()

    @property
    def rest_ok(self):
        return self.caps is not None

    @property
    def rest_write(self):
        return bool(self.caps and self.caps.get("rest_api_write"))

    # --- operations ---
    def balance(self, address) -> Decimal:
        if self.rest_ok:
            return Decimal(str(self._get("/balance/%s" % address)["balance"]))
        return Decimal(str(self._socket("balanceget", address)[0]))

    def fee_params(self) -> dict:
        """The fee_calculate arguments for the next block: the live base fee and the fork era that selects the
        size charge and what is signed. {} if the node does not expose them (pre-fork)."""
        if not self.rest_ok:
            return {}
        try:
            info = self._get("/fee")
            params = {"base_fee": Decimal(str(info["base_fee"]))}
            if info.get("fork_height") is not None and info.get("next_height") is not None:
                params.update(block=int(info["next_height"]), fork_height=int(info["fork_height"]))
            elif info.get("post_fork"):      # a node without those two keys still tells the era
                params.update(block=1, fork_height=1)
            return params
        except Exception:
            return {}

    def submit(self, tx):
        """-> (accepted: bool, reply, canonical txid or None)."""
        if self.transport == "rest" and not self.rest_write:
            raise RuntimeError("node does not accept REST submission (rest_api_write is off)")
        if self.rest_write:
            reply = self._post("/transaction", {"transaction": list(tx)})
            result = reply.get("result") or []
            txids = reply.get("txids") or [None]
            return "Success" in [str(x) for x in result], reply, txids[0]
        for _ in range(3):
            try:
                reply = self._socket("mpinsert", list(tx))
            except Exception as e:
                reply = "*"
                print("A problem occurred: %s, retrying" % e)
            if reply != "*":  # '*' = connection cut
                return "Success" in [str(x) for x in (reply or [])], reply, None
            time.sleep(1)
        return False, reply, None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Send a Bismuth transaction without confirmation")
    parser.add_argument("amount", nargs="?")
    parser.add_argument("recipient", nargs="?")
    parser.add_argument("operation", nargs="?", default="")
    parser.add_argument("openfield", nargs="?", default="")
    parser.add_argument("wallet", nargs="?")
    parser.add_argument("confirm", nargs="?", default="")
    parser.add_argument("--fee", help="fee assumed for the local balance check (default: node's live fee)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--rest-port", type=int)
    parser.add_argument("--socket-port", type=int)
    parser.add_argument("--transport", choices=("auto", "rest", "socket"), default="auto")
    args = parser.parse_args(argv)

    config = options.Get()
    config.read()
    socket_port, rest_port = default_ports(config)

    wallet_file = args.wallet or input("Path to wallet: ")
    key, _pub_readable, private_key_readable, encrypted, _unlocked, public_key_b64encoded, address, _kf = \
        essentials.keys_load_new(wallet_file)
    if encrypted:
        key, private_key_readable = essentials.keys_unlock(private_key_readable)
    print("Using address: %s" % address)

    node = Node(args.host, args.socket_port or socket_port, args.rest_port or rest_port, args.transport)
    balance = node.balance(address)
    print("Transaction address balance: %s" % balance)

    amount_input = args.amount if args.amount is not None else input("Amount: ")
    recipient = args.recipient if args.recipient is not None else input("Recipient: ")
    if not SignerFactory.address_is_valid(recipient, post_fork=True):   # a wrong checksum is a typo at any height
        print("Wrong address format")
        return 1
    try:
        amount = amount_str(amount_input)
    except (InvalidOperation, ValueError, TypeError):
        print("Invalid amount: %s" % amount_input)
        return 1
    if Decimal(amount) < 0:
        print("Cannot use negative amounts")
        return 1
    operation, openfield = str(args.operation or ""), str(args.openfield or "")

    fee_params = node.fee_params()
    if args.fee is not None:
        fee = Decimal(str(args.fee))
    else:
        fee = essentials.fee_calculate(openfield, operation, **fee_params)
    print("Fee: %s" % fee)
    if Decimal(amount) + fee > balance:
        print("Sending more than owned")
        return 1

    if args.confirm:
        if input("Confirm (y/n): ") != "y":
            print("Transaction cancelled, user confirmation failed")
            return 1

    timestamp = "%.2f" % (time.time() - 5)  # clock-skew margin
    tx = essentials.sign_rsa(timestamp, address, recipient, amount, operation, openfield, key,
                             public_key_b64encoded,
                             post_fork=is_post_fork(fee_params.get("fork_height"), fee_params.get("block")))
    if not tx:
        print("Signing failed (locked wallet or invalid key)")
        return 1
    print("Encoded Signature: %s" % tx[4])
    if block_limits.tx_bytes(tx) > block_limits.MAX_TX_BYTES:
        print("Transaction does not fit in a block (max %d bytes)" % block_limits.MAX_TX_BYTES)
        return 1

    accepted, reply, txid = node.submit(tx)
    print("Node: %s" % (reply,))
    if txid:
        print("Transaction ID: %s" % txid)
    else:
        import bismuth_serialize   # socket path: print both era ids (no node round-trip for the canonical one)
        print("Transaction ID (pre-hf2, signature prefix): %s" % tx[4][:56])
        print("Transaction ID (post-hf2, content hash): %s"
              % bismuth_serialize.tx_id_v2_s(tx[0], tx[1], tx[2], tx[3], tx[6], tx[7]))
    return 0 if accepted else 1


if __name__ == "__main__":
    sys.exit(main())
