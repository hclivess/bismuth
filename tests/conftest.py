"""
Pytest fixtures: launch a fresh regnet node as a subprocess and hand tests a connected
dependency-light client. No external bismuthclient/bismuthcore needed.

Run from the repo root:   python3 -m pytest -v
"""
import os
import shutil
import socket
import subprocess
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if os.path.dirname(__file__) not in sys.path:
    sys.path.insert(0, os.path.dirname(__file__))
REGNET_PARAM = "regnet2"
PORT = 3030


@pytest.fixture(autouse=True)
def _isolate_process_globals():
    """Snapshot/restore PROCESS-GLOBALS that individual tests mutate, so no test can leak shared state to a
    later-collected one (failures of this class only surface in a full-suite run, not in isolation).

    * ``amounts.LEDGER_INTEGER`` — storage-mode switch. Some suites flip it to True in their setup helpers
      and historically never restored it, leaking integer mode into later decimal-mode codec vectors.
    * the ``'root'`` logger level — ``log.log()`` raises it (e.g. to DEBUG) and the log tests don't restore
      it; harmless today (nothing asserts on the level) but a latent cross-test flake, foreclosed here."""
    import logging
    import amounts
    saved_int = amounts.LEDGER_INTEGER
    saved_lvl = logging.getLogger("root").level
    try:
        yield
    finally:
        amounts.LEDGER_INTEGER = saved_int
        logging.getLogger("root").setLevel(saved_lvl)


def _port_open():
    s = socket.socket()
    s.settimeout(0.3)
    try:
        return s.connect_ex(("127.0.0.1", PORT)) == 0
    finally:
        s.close()


@pytest.fixture(scope="session")
def node_proc():
    # Start each session from a clean regnet chain: the regnet ledger + plugin stores are namespaced per
    # ledger (kvstore.store_path), so wiping them leaves a mainnet/testnet node on the same machine untouched.
    for _d in ("blockstore", "tokenindex"):
        shutil.rmtree(os.path.join(ROOT, "static/%s-regmode.db" % _d), ignore_errors=True)
    # never touch node.log: a mainnet node may be running from this directory (it ignores config_custom.toml
    # via BISMUTH_IGNORE_CONFIG_CUSTOM, so the regnet overlay below is safe for it)
    shutil.copy(os.path.join(ROOT, "tests/config_custom.toml"),
                os.path.join(ROOT, "config_custom.toml"))

    log = open(os.path.join(ROOT, "node_test.log"), "w")
    env = dict(os.environ, BISMUTH_LOG_FILE="node_regnet_test.log")
    env.pop("BISMUTH_IGNORE_CONFIG_CUSTOM", None)
    proc = subprocess.Popen([sys.executable, "node.py", REGNET_PARAM],
                            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env=env)
    # Poll for readiness instead of a blind sleep.
    deadline = time.time() + 90
    while time.time() < deadline:
        if _port_open():
            break
        if proc.poll() is not None:
            raise RuntimeError("node exited during startup; see node_test.log")
        time.sleep(0.5)
    else:
        proc.terminate()
        raise RuntimeError("regnet node did not open port 3030 in time")

    yield proc

    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        proc.kill()
    log.close()


@pytest.fixture(scope="session")
def client(node_proc):
    from _lite_client import LiteClient
    wallet = os.path.join(ROOT, "wallet.der")
    c = LiteClient(wallet, port=PORT)
    # Make sure there are some funds to play with.
    c.mine(2)
    return c
