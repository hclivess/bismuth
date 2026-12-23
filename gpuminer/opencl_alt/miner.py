"""Solo/pool GPU mining driver for Bismuth using the alternative OpenCL backend.

``mining_pool = 1`` mines for the pool at ``pool_ip`` (``host`` or ``host:port``, default port 8525) over its
HTTP protocol; ``mining_pool = 0`` mines solo: it builds and submits whole blocks through the REST API of the
node at ``node_ip`` (its port is ``port`` + 1; the node needs ``rest_api_write = true``). Getting work, checking
nonces and submitting are in ``pool/poolclient.py``, shared with the other miners; the GPU part is
``clminer.py``. Rewards go to the wallet.der in the working directory. Run it where ``heavy3a.bin`` is.
"""

import logging
import os
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _p in (ROOT, os.path.join(ROOT, "pool")):
    if _p not in sys.path:
        sys.path.append(_p)         # after this directory: options.py here is the miner's own

import mining_heavy3 as mining
import poolclient

POOL_PORT = 8525
TESTNET_PORT = 2829
WALLET = "wallet.der"


def make_client(config, wallet=WALLET):
    tor = config.tor_conf == 1
    address, sign = poolclient.load_signer(wallet) if os.path.exists(wallet) else (None, None)
    if config.pool_conf == 1:
        if not address:
            raise SystemExit("No {} here: it holds the address the pool pays".format(wallet))
        host, _, port = config.pool_ip_conf.partition(":")
        return poolclient.PoolClient(host, port or POOL_PORT, address, "opencl", tor=tor)
    if not address:
        raise SystemExit("No {} here: solo mining needs it for the reward address".format(wallet))
    port = TESTNET_PORT if "testnet" in config.version_conf else int(config.port)
    return poolclient.SoloClient(config.node_ip_conf, port + 1, address, sign,
                                 signal="hf2" if getattr(config, "fork_signal_conf", 0) else "", tor=tor)


def main():
    import clminer                  # needs pyopencl
    from options import Get
    config = Get()
    config.read()
    logging.basicConfig(level=logging.DEBUG if config.debug_conf else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    client = make_client(config)
    mining.mining_open()
    backend = clminer.ocl(config)
    try:
        backend.setupCL()
        poolclient.Miner(client, backend).run()
    except KeyboardInterrupt:
        pass
    except Exception:
        traceback.print_exc(file=sys.stdout)
        return 1
    finally:
        backend.stop()
        mining.mining_close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
