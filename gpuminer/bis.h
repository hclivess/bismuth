#ifndef BIS_H
#define BIS_H
#include "cuda_runtime.h"

#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <mutex>
#include <random>
#include <stdexcept>
#include <string>
#include <thread>

#define MAX_GPUS 10

// One launch tries every value of the 6 hex characters the kernel rewrites: 16^6 = 2^24 nonces.
#ifndef N_THREADS_PER_BLOCK
#define N_THREADS_PER_BLOCK 512
#endif
#ifndef N_BLOCKS
#define N_BLOCKS  32768
#endif
#define N_THREADS (N_THREADS_PER_BLOCK * N_BLOCKS)

#ifndef BIN_SIZE
#define BIN_SIZE 1073741824
#endif
#define RND_LEN ( BIN_SIZE / 4 )

// Heavy3 input: address (56 chars) + nonce (32) + block hash (56 chars pre-fork, 64 post-fork).
#define ADDRESS_LEN 56
#define NONCE_LEN 32
#define NONCE_VAR_POS 24        // the kernel rewrites nonce characters 24..29 = message bytes 80..85
#define NONCE_VAR_LEN 6
#define MAX_COND_CHARS 16       // hex characters of the previous hash the GPU matches; the host checks the rest
#define NOT_FOUND 0xFFFFFFFF

// What to mine, as handed over by Update().
struct Job {
        std::string address;
        std::string blockhash;
        std::string condition;  // leading hex characters of the previous block hash, 1..MAX_COND_CHARS
        std::string cb_prefix;  // pre-fork: the nonce must start with it (the pool's fork signal)
        bool new_pow = false;   // inner hash: blake2b-28 instead of sha224
};

// One kernel launch, passed by value (it lands in the constant bank). Everything that does not depend on the
// thread is computed on the host.
struct Launch {
        // sha224: state after block 1, block 2 as big-endian words (4 and 5 hold the varying characters), and
        // block 3 with its padding and length
        uint32_t midstate[8];
        uint32_t block2[16];
        uint32_t block3[16];
        // blake2b: both blocks as little-endian words (block 1 word 10 holds the varying characters), length
        uint64_t m1[16];
        uint64_t m2[16];
        uint64_t len;
        // match: the condition in the top bits of cond[0]:cond[1], and the last position it can start at
        uint32_t cond[2];
        uint32_t mask[2];
        uint32_t last_start;
};

Launch MakeLaunch(const Job& job, const std::string& nonce);
std::string NonceFromThreadId(std::string nonce, uint32_t th_id);

class BisCuda {
private:
        uint32_t* map_dev[MAX_GPUS];
        uint32_t* found_dev[MAX_GPUS];
        std::thread threads[MAX_GPUS];
        uint32_t n_devices = 0;
        std::atomic<bool> run_threads{ false };

        std::mutex mtx_job;     // guards job, have_job, error, n_failed
        Job job;
        bool have_job = false;
        std::string error;      // of the last GPU that failed
        uint32_t n_failed = 0;

        std::mutex mtx_found;
        std::string valid_nonces;       // "nonce blockhash\n" lines
        std::atomic<uint64_t> n_hashes_executed{ 0 };

        void Init(const std::string& map_file);
        void LoopDeviceThread(uint32_t dev_id);
        void FreeDevices();

public:
        explicit BisCuda(const std::string& map_file = "heavy3a.bin");
        ~BisCuda();

        // Mine this from the next launch on. Throws on input the kernels cannot handle and when
        // every GPU failed; as long as one works, it gets the new job.
        void Update(const std::string& address, const std::string& blockhash, const std::string& condition,
                bool new_pow, const std::string& cb_prefix);

        // The nonces found since the last call, one "nonce blockhash" line each: a nonce belongs to the block
        // hash it was found for, whatever Update() was given since.
        std::string ValidNoncesGet() {
                std::lock_guard<std::mutex> lock(mtx_found);
                std::string found;
                found.swap(valid_nonces);
                return found;
        }

        uint32_t ValidNoncesAvailable() {
                std::lock_guard<std::mutex> lock(mtx_found);
                return (uint32_t)valid_nonces.length();
        }

        uint64_t GetNumerOfHashesSinceLastCall() { return n_hashes_executed.exchange(0); }
};
#endif
