# Bismuth GPU miner

GPU miners for Bismuth's **Heavy3** proof-of-work, vendored into the main tree so the miner and the
node stay in lockstep (this matters across the hard fork — see the caveat below).

Two implementations are included:

| Dir | API | Source | Notes |
|---|---|---|---|
| `./` (`bis.cu`, `optihash.py`) | **CUDA** (NVIDIA) | [`bismuthfoundation/kbkminer`](https://github.com/bismuthfoundation/kbkminer) | NVIDIA; pool or solo |
| `opencl_alt/` (`kernels/heavy3.cl`, `clminer.py`, `miner.py`) | **OpenCL** (AMD/portable) | [`bismuthfoundation/Bismuth-GPU-miner`](https://github.com/bismuthfoundation/Bismuth-GPU-miner) | AMD/cross-vendor; pool or solo |

Copyright/attribution and licensing are preserved from the upstream repos (`LICENSE`,
`README_kbkminer.md`). Original authors: Hclivess, Primedigger, Maccaspacca, SylvainDeaure (2017),
kbk and geho2 (2021); OpenCL miner by gladimor.

## How it works

Heavy3 = `sha224(address + nonce + block_hash)` (blake2b-28 after the hf2 fork) → **anneal** (7 random-access XOR lookups into
the 1 GB `heavy3a.bin` "junction noise" file — the memory-hard step) → the difficulty is the longest
prefix of the block hash's bits that appears as a *substring* of the annealed result. The GPU loads
that 1 GB table into VRAM (hence the ~1.1 GB minimum) and brute-forces nonces in parallel; candidate
nonces are verified on the CPU (`mining_heavy3.diffme_heavy3`) and submitted.

After the fork, `block_hash` is not the previous block's hash but the 64-character work hash of the block being mined
([doc/21](../doc/21-mining.md)). The work a miner gets says which hash to run; nothing has to be switched by hand.

Both miners get and submit work through [`../pool/poolclient.py`](../pool/poolclient.py), shared with the CPU miner:

- **pool** (default): `GET /work` / `POST /share` of an Optipoolware pool ([doc/39](../doc/39-pool-mining.md));
- **solo**: they build the whole block from the node's REST API and submit it to `POST /api/block`. The node needs
  `rest_api = true` and `rest_api_write = true`. Before the fork the coinbase must be signed, so solo mining needs an
  unencrypted RSA `wallet.der`; after it an address is enough.

They ask for work every 2 s, so a new block is noticed quickly, and re-check every nonce before sending it.

## Build & run (CUDA / kbkminer)

```
sudo apt install nvidia-cuda-toolkit cmake python3-pybind11
cd gpuminer && chmod +x mycompile.sh && ./mycompile.sh     # builds bis.so
cd .. && cp gpuminer/{bis.so,optihash.py,minerconfig.py,miner.toml} .    # next to node.py and heavy3a.bin
# edit miner.toml: miner_address, mining_ip (the pool), port
python3 optihash.py
```

`optihash.py` needs the repository around it (`pool/`, `mining_heavy3.py`) and runs where `heavy3a.bin` is (it is
generated if missing). Rebuild `bis.so` after updating: an older one does not fit the current `optihash.py`.

For solo mining add to `miner.toml`: `solo = 1` and, if they differ from the defaults, `node_ip = "127.0.0.1"`,
`node_port = 5659` (REST), `wallet = "wallet.der"`, `fork_signal = 1` (vote for hf2, only once the rig is proven ready).

## Build & run (OpenCL)

```
pip install pyopencl numpy                                 # plus the GPU vendor's OpenCL driver
# edit gpuminer/opencl_alt/config.toml (or config_custom.toml next to it)
python3 gpuminer/opencl_alt/miner.py                       # from the directory with heavy3a.bin and wallet.der
```

| Key | Meaning |
|---|---|
| `mining_pool` | `1` = pool, `0` = solo |
| `pool_ip` | the pool, `host` or `host:port` (default port 8525) |
| `node_ip`, `port` | solo: the node and its socket port; the REST API is expected on `port` + 1 |
| `opencl_hash_count`, `opencl_thread_multiplier` | size of the first batch; it then grows by itself |
| `opencl_disable_device` | numbers of the devices not to use |
| `tor` | `1` = through the local Tor proxy |

Rewards go to the address in `wallet.der`. The driver must allow a single 1 GB buffer. Solo mining with this miner cannot
signal hf2. The other keys are left from older versions and do nothing.

**Config is TOML** (`gpuminer/minerconfig.py`, stdlib `tomllib`): the CUDA miner reads `miner.toml`, the
OpenCL miner reads `opencl_alt/config.toml` plus an optional `opencl_alt/config_custom.toml` that
overrides it key by key. A pre-TOML `miner.txt` / `config.txt` / `config_custom.txt` is migrated
automatically on first start (verified to load identically, then kept as `<name>.migrated`).

## ⚠️ Not run on a GPU here

The build host has no GPU, CUDA or OpenCL runtime. What the tests prove: both kernels, compiled for the CPU, give exactly
the results of `mining_heavy3.diffme_heavy3` for both inner hashes and both hash lengths (`tests/test_cuda_kernel.py`,
`tests/test_opencl_kernel.py`), and the host code mines blocks that a stand-in node and the real pool accept. Not proven:
that `nvcc` and vendor OpenCL compilers accept the code as it is, and its speed. Try it on real hardware before relying on it, and
before signalling hf2 from it. `opencl_alt/tests/test_heavy3_kernel.py` checks the kernel on any installed OpenCL runtime
(`python3 -m pytest gpuminer/opencl_alt/tests`).

The miners and `mining_heavy3.py` must always agree: a change of the PoW has to be made in `bis.cu` and `heavy3.cl` too.
