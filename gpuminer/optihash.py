# optihash.py v 0.40-cuda, Python 3.8 or better
# CUDA GPU miner for Bismuth: pool mining (Optipoolware) or solo against a node
# Copyright Hclivess, Primedigger, Maccaspacca, SylvainDeaure 2017
# kbk and geho2, 2021
# .

"""CUDA miner for Bismuth.

The Heavy3 nonce search runs in the CUDA extension ``bis`` (bis.cu), for both inner hashes: sha224 before the
hf2 fork, blake2b after it; the work says which. ``pool/poolclient.py`` gets the work, re-checks every nonce
with the consensus function and submits it, over the pool's HTTP protocol or, with ``solo = 1``, to a node's
REST API. Settings: ``miner.toml``. Run it where ``heavy3a.bin`` is.
"""

import logging
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _root in (HERE, os.path.dirname(HERE)):         # copied next to node.py, or run from gpuminer/
    if os.path.exists(os.path.join(_root, "pool", "poolclient.py")):
        sys.path[1:1] = [_root, os.path.join(_root, "pool")]
        break
import minerconfig
import mining_heavy3 as mining
import poolclient

__version__ = '0.4.0-cuda'

# load config (miner.toml next to this script; a legacy miner.txt is migrated once -- minerconfig.py)
# solo, node_ip, node_port, wallet and fork_signal are optional.
SCHEMA = {"port": "str", "mining_ip": "str", "mining_threads": "str", "tor": "int", "miner_address": "str",
          "miner_name": "str", "nonce_time": "int", "hashcount": "int", "solo": "int",
          "node_ip": "str", "node_port": "int", "wallet": "str", "fork_signal": "int"}

app_log = logging.getLogger("optihash")


class CudaBackend:
    """The ``bis`` extension as a poolclient.Miner backend."""

    def __init__(self, bis_cuda):
        self.bis = bis_cuda

    def update(self, work):
        self.bis.Update(work.address, work.blockhash, poolclient.prefilter(work), work.new_pow, work.cb_prefix)

    def candidates(self, timeout):
        found = self._found()
        if not found:
            time.sleep(timeout)
            found = self._found()
        return found

    def _found(self):
        """``nonce blockhash`` lines -> (blockhash, nonce)."""
        return [(h, n) for n, h in (line.split() for line in self.bis.ValidNoncesGet().splitlines())]

    def hashes(self):
        return self.bis.GetNumerOfHashesSinceLastCall()


def make_client(cfg):
    tor = cfg.get("tor", 0) == 1
    if not cfg.get("solo", 0):
        return poolclient.PoolClient(cfg["mining_ip"], cfg["port"], cfg["miner_address"], cfg["miner_name"], tor=tor)
    wallet = cfg.get("wallet", "wallet.der")
    address, sign = poolclient.load_signer(wallet) if os.path.exists(wallet) else (cfg["miner_address"], None)
    signal = "hf2" if cfg.get("fork_signal", 0) else ""
    app_log.info("Solo mining for %s", address)
    return poolclient.SoloClient(cfg.get("node_ip", "127.0.0.1"), cfg.get("node_port", 5659), address, sign,
                                 signal=signal, tor=tor)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    cfg = minerconfig.load(HERE, "miner.toml", SCHEMA, legacy="miner.txt")
    import bis                                      # the compiled CUDA code
    client = make_client(cfg)
    mining.mining_open()
    try:
        poolclient.Miner(client, CudaBackend(bis.BisCuda()), report_every=max(1, cfg["nonce_time"])).run()
    except KeyboardInterrupt:
        pass
    finally:
        mining.mining_close()


if __name__ == '__main__':
    main()
