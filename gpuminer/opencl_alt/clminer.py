"""OpenCL device backend for the alternative GPU miner.

The low-level half of the ``opencl_alt`` miner, used by ``miner.py``. It discovers the OpenCL GPUs, compiles
``kernels/heavy3.cl`` (Heavy3 with either inner hash: sha224 before the hf2 fork, blake2b after it), uploads the
1 GB Heavy3 map and runs each device in its own thread. Found nonces go onto a queue, tagged with the block hash
they were found for. No node or network logic here: ``ocl`` is a backend for ``poolclient.Miner``.
"""

import logging
import os
import queue
import secrets
import threading
import time

import numpy as np
import pyopencl as cl

import mining_heavy3 as mining

KERNEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kernels", "heavy3.cl")
MAX_FOUND = 256             # result slots per launch
LAUNCH_SECONDS = 0.2        # the batch grows until one launch takes about this long
MAX_BATCH = 1 << 26

log = logging.getLogger("clminer")


class oclResultQueue:
    """Thread-safe queue of the (blockhash, nonce) candidates produced by the GPU device threads."""
    def __init__(self):
        self.resultQueue_ = queue.Queue()

    def getCandidates(self, timeout):
        """Everything found so far; waits up to ``timeout`` seconds for the first one."""
        found = []
        try:
            found.append(self.resultQueue_.get(timeout=timeout))
            while True:
                found.append(self.resultQueue_.get_nowait())
        except queue.Empty:
            return found

    def pushCandidate(self, candidate):
        self.resultQueue_.put(candidate)


class oclDevice:
    """One managed OpenCL GPU: kernel setup plus the mining loop."""
    def __init__(self, threadId, platform, device, resultQueue):
        self.threadId_ = threadId
        self.platform_ = platform
        self.device_ = device
        self.resultQueue_ = resultQueue
        self.thread_ = None
        self.running_ = False
        self.batch_ = 0
        self.hashes_ = 0
        self.lock_ = threading.Lock()       # guards work_ and hashes_
        self.work_ = None

    def getName(self):
        return self.device_.name

    def setupCL(self, hash_count, thread_multiplier):
        """Create the context, compile the kernel and upload the Heavy3 map (mining_heavy3 must be open)."""
        log.info("Setting up %s", self.getName())
        self.wgs_ = self.device_.max_work_group_size
        self.batch_ = max(1, hash_count * thread_multiplier) * self.wgs_
        map_size = len(mining.MMAP)
        if self.device_.max_mem_alloc_size < map_size:
            raise RuntimeError("{}: the driver allows buffers of {} MB only, Heavy3 needs {} MB".format(
                self.getName(), self.device_.max_mem_alloc_size >> 20, map_size >> 20))
        self.ctx_ = cl.Context(devices=[self.device_], properties=[(cl.context_properties.PLATFORM, self.platform_)])
        self.queue_ = cl.CommandQueue(self.ctx_, self.device_)
        with open(KERNEL) as clfile:
            self.program_ = cl.Program(self.ctx_, clfile.read()).build()
        self.kernel_ = cl.Kernel(self.program_, "mine_heavy3")
        self.map_ = self._const(np.frombuffer(mining.MMAP, dtype=np.uint8))
        self.count_ = cl.Buffer(self.ctx_, cl.mem_flags.READ_WRITE, 4)
        self.nonces_ = cl.Buffer(self.ctx_, cl.mem_flags.READ_WRITE, 8 * MAX_FOUND)
        self.diffs_ = cl.Buffer(self.ctx_, cl.mem_flags.READ_WRITE, 4 * MAX_FOUND)

    def _const(self, data):
        if isinstance(data, str):
            data = np.frombuffer(data.encode("ascii"), dtype=np.uint8)
        return cl.Buffer(self.ctx_, cl.mem_flags.READ_ONLY | cl.mem_flags.COPY_HOST_PTR, hostbuf=data)

    def setWork(self, work):
        """Mine this from the next launch on."""
        if len(work.address) + len(work.cb_prefix) + 16 + len(work.blockhash) > 256:
            raise ValueError("the coinbase prefix is too long")
        with self.lock_:
            self.work_ = work

    def takeHashes(self):
        with self.lock_:
            n, self.hashes_ = self.hashes_, 0
            return n

    def prepare(self, work):
        """The kernel's per-job arguments: (what comes before base, new_pow; what comes after)."""
        prefix, cond = work.address + work.cb_prefix, mining.bin_convert(work.prev_hash)
        chars = min(8, work.diff // 8)      # whole hex characters the result must contain
        want = int(work.prev_hash[:chars].ljust(8, "0"), 16) if chars else 0
        mask = (0xffffffff << (32 - 4 * chars)) & 0xffffffff if chars else 0
        return (self._const(prefix), np.uint32(len(prefix)), self._const(work.blockhash),
                np.uint32(len(work.blockhash))), \
            (np.uint32(work.new_pow), self.map_, np.uint32(mining.RND_LEN), self._const(cond), np.uint32(len(cond)),
             np.uint32(work.diff), np.uint32(want), np.uint32(mask), self.count_, self.nonces_, self.diffs_,
             np.uint32(MAX_FOUND))

    def launch(self, args, base, size):
        """Try the ``size`` nonces from ``base`` on; returns the winners as integers."""
        before, after = args
        cl.enqueue_copy(self.queue_, self.count_, np.zeros(1, dtype=np.uint32))
        self.kernel_(self.queue_, (size,), None, *before, np.uint64(base), *after)
        count = np.zeros(1, dtype=np.uint32)
        cl.enqueue_copy(self.queue_, count, self.count_)
        n = min(int(count[0]), MAX_FOUND)
        if not n:
            return []
        nonces = np.zeros(MAX_FOUND, dtype=np.uint64)
        cl.enqueue_copy(self.queue_, nonces, self.nonces_)
        return [int(x) for x in nonces[:n]]

    def processLoop(self):
        """The device thread body."""
        work = args = None
        base = 0
        try:
            while self.running_:
                with self.lock_:
                    new = self.work_
                if new is None:
                    time.sleep(0.02)
                    continue
                if new is not work:
                    work, args = new, self.prepare(new)
                    # 0xa...: the pool wants a letter a-f in every nonce. The random 60 bits below it keep
                    # miners and restarts apart; the last launch cannot run past the top.
                    base = (0xa << 60) | (secrets.randbits(59) & ~(MAX_BATCH - 1))
                start = time.time()
                for nonce in self.launch(args, base, self.batch_):
                    self.resultQueue_.pushCandidate((work.blockhash, work.cb_prefix + "%016x" % nonce))
                took = time.time() - start
                base += self.batch_
                with self.lock_:
                    self.hashes_ += self.batch_
                if took < LAUNCH_SECONDS / 2 and self.batch_ * 2 <= MAX_BATCH:
                    self.batch_ *= 2
        except Exception:
            log.exception("Device %s failed", self.getName())
            self.running_ = False

    def startMining(self):
        """Start this device's mining thread (no-op if already running)."""
        if self.thread_ is None:
            self.running_ = True
            self.thread_ = threading.Thread(target=self.processLoop, daemon=True)
            self.thread_.start()

    def stopMining(self):
        """Signal the mining thread to stop and wait for it to finish."""
        self.running_ = False
        if self.thread_ is not None:
            self.thread_.join()


class ocl:
    """All enabled OpenCL GPUs as one ``poolclient.Miner`` backend."""
    def __init__(self, config):
        self.config_ = config
        self.results_ = oclResultQueue()
        self.devices_ = []

    def setupCL(self):
        """Find every OpenCL GPU on all platforms and set up those not in the config's disable list."""
        found = [(p, d) for p in cl.get_platforms() for d in self._gpus(p)]
        for i, (platform, device) in enumerate(found):
            skip = i in self.config_.opencl_disable_device_conf
            log.info("Device %d: %s%s", i, device.name, " (disabled)" if skip else "")
            if skip:
                continue
            dev = oclDevice(i + 1, platform, device, self.results_)
            dev.setupCL(self.config_.opencl_hash_count_conf, self.config_.opencl_thread_multiplier_conf)
            self.devices_.append(dev)
        if not self.devices_:
            raise RuntimeError("No usable OpenCL GPU found")

    @staticmethod
    def _gpus(platform):
        try:
            return platform.get_devices(device_type=cl.device_type.GPU)
        except Exception:                   # some platforms raise instead of returning an empty list
            return []

    # -- poolclient.Miner backend
    def update(self, work):
        alive = [d for d in self.devices_ if d.thread_ is None or d.running_]
        if not alive:
            raise RuntimeError("every OpenCL device has failed")
        for d in alive:
            d.setWork(work)
            d.startMining()

    def candidates(self, timeout):
        return self.results_.getCandidates(timeout)

    def hashes(self):
        return sum(d.takeHashes() for d in self.devices_)

    def stop(self):
        for d in self.devices_:
            d.stopMining()
