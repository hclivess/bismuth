"""
Smoke test of a packaged node (build.py): unpack the archive, run the program's own check, then run it as a regnet
node across the hf2 activation, with a token issued on each side, and stop it.

Usage:  python tests/packaged_smoke.py dist/bismuth-node-<version>-<os>-<arch>.<zip|tar.gz>
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE)]

from _lite_client import LiteClient  # noqa: E402

API = "http://127.0.0.1:3031/api/"


def api(path):
    with urllib.request.urlopen(API + path, timeout=30) as r:
        return json.load(r)


def wait(what, ready, proc, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit(f"the node exited with code {proc.returncode} while waiting for {what}")
        try:
            result = ready()
        except (OSError, RuntimeError):
            result = None
        if result:
            print("ok:", what, flush=True)
            return result
        time.sleep(0.5)
    raise SystemExit(f"timed out waiting for {what}")


def token_listed(name):
    return name in json.dumps(api("tokens"))


def drive(folder, proc):
    wait("the REST API", lambda: api("status"), proc)
    client = LiteClient(os.path.join(folder, "wallet.der"))
    client.mine(5)
    client.send(client.address, 0, "token:issue", "smokeone:1000")
    client.mine(1)
    wait("a token issued before hf2", lambda: token_listed("smokeone"), proc)
    while not client._post_fork_next():
        if client.block_height() > 100:
            raise SystemExit("hf2 did not activate by block 100")
        client.mine(1)
    client.mine(3)
    client.send(client.address, 0, "token:issue", "smoketwo:1000")
    client.mine(1)
    wait("a token issued after hf2", lambda: token_listed("smoketwo"), proc)
    print("ok: hf2 active, tip", client.block_height(), flush=True)


def main(archive):
    work = tempfile.mkdtemp(prefix="bismuth-smoke-")
    shutil.unpack_archive(archive, work)
    (name,) = os.listdir(work)
    folder = os.path.join(work, name)
    program = os.path.join(folder, "bismuth-node" + (".exe" if os.name == "nt" else ""))
    env = {k: v for k, v in os.environ.items() if not k.startswith("BISMUTH_")}
    # started from another folder: the node has to find its files beside the program
    subprocess.run([program], cwd=work, env=dict(env, BISMUTH_SELFTEST="1"), check=True, timeout=300)
    shutil.copy(os.path.join(HERE, "config_custom.toml"), folder)
    output = os.path.join(work, "output.txt")
    with open(output, "w") as log:
        proc = subprocess.Popen([program], cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            drive(folder, proc)
            proc.terminate()
            code = proc.wait(60)
            if os.name != "nt" and code != 0:          # Windows has no SIGTERM: terminate() just ends it
                raise SystemExit(f"the node stopped with exit code {code}")
        except BaseException:
            proc.kill()
            proc.wait()
            with open(output, errors="replace") as fh:
                print(fh.read()[-8000:])
            raise
    shutil.rmtree(work, ignore_errors=True)
    print("ok: packaged node")


if __name__ == "__main__":
    main(sys.argv[1])
