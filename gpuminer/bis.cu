// Heavy3 nonce search: inner hash (sha224 pre-fork, blake2b-28 post-fork) of address + nonce + block hash,
// anneal against heavy3a.bin, then look for the first characters of the block hash in the 56-character result.
// The host re-checks every hit with mining_heavy3.diffme_heavy3. tests/test_cuda_kernel.py compiles this file
// for the CPU and compares it with that function.
#include "bis.h"

#define ROTR32(x, n) (((x) >> (n)) | ((x) << (32 - (n))))       // nvcc turns these into funnel shifts
#define ROTR64(x, n) (((x) >> (n)) | ((x) << (64 - (n))))

#define SHA2_CH(x, y, z)  ((x & (y ^ z)) ^ z)
#define SHA2_MAJ(x, y, z) ((x & (y | z)) | (y & z))
#define SHA256_F1(x) (ROTR32(x,  2) ^ ROTR32(x, 13) ^ ROTR32(x, 22))
#define SHA256_F2(x) (ROTR32(x,  6) ^ ROTR32(x, 11) ^ ROTR32(x, 25))
#define SHA256_F3(x) (ROTR32(x,  7) ^ ROTR32(x, 18) ^ (x >>  3))
#define SHA256_F4(x) (ROTR32(x, 17) ^ ROTR32(x, 19) ^ (x >> 10))

#define SHA256_K_VALUES { \
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, \
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, \
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, \
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, \
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, \
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, \
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3, \
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2 }

#define BLAKE2B_IV_VALUES { \
        0x6a09e667f3bcc908ULL, 0xbb67ae8584caa73bULL, 0x3c6ef372fe94f82bULL, 0xa54ff53a5f1d36f1ULL, \
        0x510e527fade682d1ULL, 0x9b05688c2b3e6c1fULL, 0x1f83d9abfb41bd6bULL, 0x5be0cd19137e2179ULL }

__device__ __constant__ uint32_t const sha256_k[64] = SHA256_K_VALUES;
static uint32_t const sha256_k_cpu[64] = SHA256_K_VALUES;
__device__ __constant__ uint64_t const blake2b_iv[8] = BLAKE2B_IV_VALUES;

// The i-th varying nonce character: hex digit i of the thread id, least significant first.
__device__ __host__ __forceinline__ uint32_t nonceChar(uint32_t th_id, uint32_t i) {
        uint32_t const d = (th_id >> (4 * i)) & 0xF;
        return d < 10 ? '0' + d : 'a' + (d - 10);
}

// One sha256 compression; w (the 16 message words) is overwritten. k: the round constants of this side.
__device__ __host__ __forceinline__ void sha256Transform(uint32_t* w, uint32_t* h, const uint32_t* k) {
        uint32_t v[8];
        for (int j = 0; j < 8; j++) { v[j] = h[j]; }
#pragma unroll
        for (int j = 0; j < 64; j++) {
                if (j > 15) {
                        w[j & 15] += SHA256_F4(w[(j - 2) & 15]) + w[(j - 7) & 15] + SHA256_F3(w[(j - 15) & 15]);
                }
                uint32_t const t1 = v[7] + SHA256_F2(v[4]) + SHA2_CH(v[4], v[5], v[6]) + k[j] + w[j & 15];
                uint32_t const t2 = SHA256_F1(v[0]) + SHA2_MAJ(v[0], v[1], v[2]);
                v[7] = v[6]; v[6] = v[5]; v[5] = v[4]; v[4] = v[3] + t1;
                v[3] = v[2]; v[2] = v[1]; v[1] = v[0]; v[0] = t1 + t2;
        }
        for (int j = 0; j < 8; j++) { h[j] += v[j]; }
}

#define B2B_G(a, b, c, d, x, y) \
        do { a += b + x; d = ROTR64(d ^ a, 32); c += d; b = ROTR64(b ^ c, 24); \
             a += b + y; d = ROTR64(d ^ a, 16); c += d; b = ROTR64(b ^ c, 63); } while (0)

// Literal message indices: the 16 words stay in registers.
#define B2B_ROUND(s0, s1, s2, s3, s4, s5, s6, s7, s8, s9, s10, s11, s12, s13, s14, s15) \
        do { B2B_G(v[0], v[4], v[ 8], v[12], m[ s0], m[ s1]); \
             B2B_G(v[1], v[5], v[ 9], v[13], m[ s2], m[ s3]); \
             B2B_G(v[2], v[6], v[10], v[14], m[ s4], m[ s5]); \
             B2B_G(v[3], v[7], v[11], v[15], m[ s6], m[ s7]); \
             B2B_G(v[0], v[5], v[10], v[15], m[ s8], m[ s9]); \
             B2B_G(v[1], v[6], v[11], v[12], m[s10], m[s11]); \
             B2B_G(v[2], v[7], v[ 8], v[13], m[s12], m[s13]); \
             B2B_G(v[3], v[4], v[ 9], v[14], m[s14], m[s15]); } while (0)

__device__ __forceinline__ void blake2bCompress(uint64_t* h, const uint64_t* m, uint64_t t, bool last) {
        uint64_t v[16];
        for (int i = 0; i < 8; i++) { v[i] = h[i]; v[i + 8] = blake2b_iv[i]; }
        v[12] ^= t;
        if (last) { v[14] = ~v[14]; }
        B2B_ROUND(0, 1, 2, 3, 4, 5, 6, 7, 8, 9,10,11,12,13,14,15);
        B2B_ROUND(14,10, 4, 8, 9,15,13, 6, 1,12, 0, 2,11, 7, 5, 3);
        B2B_ROUND(11, 8,12, 0, 5, 2,15,13,10,14, 3, 6, 7, 1, 9, 4);
        B2B_ROUND(7, 9, 3, 1,13,12,11,14, 2, 6, 5,10, 4, 0,15, 8);
        B2B_ROUND(9, 0, 5, 7, 2, 4,10,15,14, 1,11,12, 6, 8, 3,13);
        B2B_ROUND(2,12, 6,10, 0,11, 8, 3, 4,13, 7, 5,15,14, 1, 9);
        B2B_ROUND(12, 5, 1,15,14,13, 4,10, 0, 7, 6, 3, 9, 2, 8,11);
        B2B_ROUND(13,11, 7,14,12, 1, 3, 9, 5, 0,15, 4, 8, 6, 2,10);
        B2B_ROUND(6,15,14, 9,11, 3, 0, 8,12, 2,13, 7, 1, 4,10, 5);
        B2B_ROUND(10, 2, 8, 4, 7, 6, 1, 5,15,11, 9,14, 3,12,13, 0);
        B2B_ROUND(0, 1, 2, 3, 4, 5, 6, 7, 8, 9,10,11,12,13,14,15);
        B2B_ROUND(14,10, 4, 8, 9,15,13, 6, 1,12, 0, 2,11, 7, 5, 3);
        for (int i = 0; i < 8; i++) { h[i] ^= v[i] ^ v[i + 8]; }
}

// The inner hashes leave the 224-bit digest in hash[0..6], most significant word first.
__device__ __forceinline__ void innerSha224(const Launch& l, uint32_t th_id, uint32_t* hash) {
        uint32_t h[8], w[16];
        for (int i = 0; i < 8; i++) { h[i] = l.midstate[i]; }
        for (int i = 0; i < 16; i++) { w[i] = l.block2[i]; }
        w[4] = (nonceChar(th_id, 0) << 24) | (nonceChar(th_id, 1) << 16) | (nonceChar(th_id, 2) << 8) | nonceChar(th_id, 3);
        w[5] = (w[5] & 0x0000FFFF) | (nonceChar(th_id, 4) << 24) | (nonceChar(th_id, 5) << 16);
        sha256Transform(w, h, sha256_k);
        for (int i = 0; i < 16; i++) { w[i] = l.block3[i]; }
        sha256Transform(w, h, sha256_k);
        for (int i = 0; i < 7; i++) { hash[i] = h[i]; }
}

__device__ __forceinline__ uint32_t byteSwap32(uint32_t x) {
        return (x >> 24) | ((x >> 8) & 0xFF00) | ((x << 8) & 0xFF0000) | (x << 24);
}

__device__ __forceinline__ void innerBlake2b28(const Launch& l, uint32_t th_id, uint32_t* hash) {
        uint64_t h[8], m[16];
        for (int i = 0; i < 8; i++) { h[i] = blake2b_iv[i]; }
        h[0] ^= 0x01010000 ^ 28;        // unkeyed, 28-byte digest
        for (int i = 0; i < 16; i++) { m[i] = l.m1[i]; }
        uint64_t chars = 0;
#pragma unroll
        for (int i = 0; i < NONCE_VAR_LEN; i++) { chars |= (uint64_t)nonceChar(th_id, i) << (8 * i); }
        m[10] = (m[10] & 0xFFFF000000000000ULL) | chars;
        blake2bCompress(h, m, 128, false);
        blake2bCompress(h, l.m2, l.len, true);
        for (int i = 0; i < 7; i++) { hash[i] = byteSwap32((uint32_t)(h[i / 2] >> (32 * (i & 1)))); }
}

__device__ __forceinline__ void anneal3(const uint32_t* map, uint32_t* hash) {
        uint32_t const index = (hash[6] & ~0x7u) % RND_LEN;
        for (int i = 0; i < 7; i++) { hash[i] ^= map[index + 6 - i]; }
}

// Is the condition anywhere in the 56 hex characters of hash?
__device__ __forceinline__ bool matches(const Launch& l, const uint32_t* hash) {
        bool found = false;
#pragma unroll
        for (uint32_t i = 0; i < 7; i++) {
                uint32_t const a = hash[i], b = i < 6 ? hash[i + 1] : 0, c = i < 5 ? hash[i + 2] : 0;
#pragma unroll
                for (uint32_t s = 0; s < 8; s++) {
                        uint32_t const hi = s ? (a << (4 * s)) | (b >> (32 - 4 * s)) : a;
                        uint32_t const lo = s ? (b << (4 * s)) | (c >> (32 - 4 * s)) : b;
                        found |= (((hi ^ l.cond[0]) & l.mask[0]) | ((lo ^ l.cond[1]) & l.mask[1])) == 0
                                && i * 8 + s <= l.last_start;
                }
        }
        return found;
}

// Both kernels report one matching thread. Two in one launch are rare at any useful share difficulty.
__global__ void heavy3_sha224(const Launch launch, const uint32_t* map, uint32_t* found) {
        uint32_t const th_id = blockIdx.x * blockDim.x + threadIdx.x;
        uint32_t hash[7];
        innerSha224(launch, th_id, hash);
        anneal3(map, hash);
        if (matches(launch, hash)) { *found = th_id; }
}

__global__ void heavy3_blake2b(const Launch launch, const uint32_t* map, uint32_t* found) {
        uint32_t const th_id = blockIdx.x * blockDim.x + threadIdx.x;
        uint32_t hash[7];
        innerBlake2b28(launch, th_id, hash);
        anneal3(map, hash);
        if (matches(launch, hash)) { *found = th_id; }
}

//
// Host side
//

static void cur(cudaError_t error) {
        if (error != cudaSuccess) { throw std::runtime_error(cudaGetErrorString(error)); }
}

std::string NonceFromThreadId(std::string nonce, uint32_t th_id) {
        for (uint32_t i = 0; i < NONCE_VAR_LEN; i++) { nonce[NONCE_VAR_POS + i] = (char)nonceChar(th_id, i); }
        return nonce;
}

static uint32_t be32(const unsigned char* p) {
        return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
}

static uint64_t le64(const unsigned char* p) {
        uint64_t x = 0;
        for (int i = 0; i < 8; i++) { x |= (uint64_t)p[i] << (8 * i); }
        return x;
}

Launch MakeLaunch(const Job& job, const std::string& nonce) {
        std::string const msg = job.address + nonce + job.blockhash;
        Launch l = Launch();
        unsigned char buf[256];

        // sha224: three 64-byte blocks, for 144 and 152 message bytes alike
        memset(buf, 0, sizeof(buf));
        memcpy(buf, msg.data(), msg.size());
        buf[msg.size()] = 0x80;
        uint32_t w[16];
        for (int i = 0; i < 16; i++) {
                w[i] = be32(buf + 4 * i);
                l.block2[i] = be32(buf + 64 + 4 * i);
                l.block3[i] = be32(buf + 128 + 4 * i);
        }
        l.block3[15] = (uint32_t)msg.size() * 8;
        uint32_t const init[8] = { 0xc1059ed8, 0x367cd507, 0x3070dd17, 0xf70e5939, 0xffc00b31, 0x68581511, 0x64f98fa7, 0xbefa4fa4 };
        memcpy(l.midstate, init, sizeof(init));
        sha256Transform(w, l.midstate, sha256_k_cpu);

        // blake2b: two 128-byte blocks, zero padded
        buf[msg.size()] = 0;
        for (int i = 0; i < 16; i++) {
                l.m1[i] = le64(buf + 8 * i);
                l.m2[i] = le64(buf + 128 + 8 * i);
        }
        l.len = msg.size();

        for (size_t i = 0; i < job.condition.size(); i++) {
                uint32_t const shift = 28 - 4 * (i % 8);
                l.cond[i / 8] |= (uint32_t)std::stoul(job.condition.substr(i, 1), nullptr, 16) << shift;
                l.mask[i / 8] |= 0xFu << shift;
        }
        l.last_start = 56 - (uint32_t)job.condition.size();
        return l;
}

BisCuda::BisCuda(const std::string& map_file) {
        for (int i = 0; i < MAX_GPUS; i++) { map_dev[i] = NULL; found_dev[i] = NULL; }
        try {
                Init(map_file);
        }
        catch (...) {
                FreeDevices();
                throw;
        }
        run_threads = true;
        for (uint32_t i = 0; i < n_devices; i++) { threads[i] = std::thread(&BisCuda::LoopDeviceThread, this, i); }
}

BisCuda::~BisCuda() {
        run_threads = false;
        for (uint32_t i = 0; i < n_devices; i++) {
                if (threads[i].joinable()) { threads[i].join(); }
        }
        FreeDevices();
        std::cout << "BisCuda exited" << std::endl;
}

void BisCuda::Init(const std::string& map_file) {
        int count = 0;
        cur(cudaGetDeviceCount(&count));
        if (count < 1) { throw std::runtime_error("No CUDA device found"); }
        n_devices = count > MAX_GPUS ? MAX_GPUS : count;

        std::cout << "Loading " << map_file << std::endl;
        FILE* in_file = fopen(map_file.c_str(), "rb");
        if (in_file == NULL) { throw std::runtime_error("Could not open " + map_file); }
        uint32_t* map_host = (uint32_t*)malloc(BIN_SIZE);
        size_t const got = map_host ? fread(map_host, 1, BIN_SIZE, in_file) : 0;
        fclose(in_file);
        try {
                if (got != BIN_SIZE) { throw std::runtime_error("Could not load " + map_file + ": wrong size or no memory"); }
                for (uint32_t i = 0; i < n_devices; i++) {
                        cur(cudaSetDevice(i));
                        cur(cudaMalloc((void**)&found_dev[i], sizeof(uint32_t)));
                        cur(cudaMalloc((void**)&map_dev[i], BIN_SIZE));
                        cur(cudaMemcpy(map_dev[i], map_host, BIN_SIZE, cudaMemcpyHostToDevice));
                }
        }
        catch (...) {
                free(map_host);
                throw;
        }
        free(map_host);
        std::cout << n_devices << " CUDA device(s) ready" << std::endl;
}

void BisCuda::FreeDevices() {
        for (uint32_t i = 0; i < n_devices; i++) {
                cudaSetDevice(i);
                if (map_dev[i]) { cudaFree(map_dev[i]); map_dev[i] = NULL; }
                if (found_dev[i]) { cudaFree(found_dev[i]); found_dev[i] = NULL; }
        }
}

void BisCuda::Update(const std::string& address, const std::string& blockhash, const std::string& condition,
        bool new_pow, const std::string& cb_prefix) {
        if (address.size() != ADDRESS_LEN) { throw std::invalid_argument("the address must have 56 characters"); }
        if (blockhash.size() != 56 && blockhash.size() != 64) { throw std::invalid_argument("the block hash must have 56 or 64 characters"); }
        if (condition.empty() || condition.find_first_not_of("0123456789abcdef") != std::string::npos) {
                throw std::invalid_argument("the mining condition must be hex characters");
        }
        if (cb_prefix.size() > NONCE_VAR_POS) { throw std::invalid_argument("the coinbase prefix is too long"); }
        Job j;
        j.address = address;
        j.blockhash = blockhash;
        j.condition = condition.substr(0, MAX_COND_CHARS);
        j.cb_prefix = cb_prefix;
        j.new_pow = new_pow;
        std::lock_guard<std::mutex> lock(mtx_job);
        job = j;
        have_job = true;
        if (n_failed >= n_devices) { throw std::runtime_error(error); }
}

void BisCuda::LoopDeviceThread(uint32_t dev_id) {
        try {
                cur(cudaSetDevice(dev_id));
                std::random_device seed;
                std::mt19937_64 rng(((uint64_t)seed() << 32) ^ seed() ^ dev_id);
                while (run_threads) {
                        // a private copy: the job may be replaced while this launch runs
                        Job j;
                        bool ready;
                        {
                                std::lock_guard<std::mutex> lock(mtx_job);
                                ready = have_job;
                                j = job;
                        }
                        if (!ready) {
                                std::this_thread::sleep_for(std::chrono::milliseconds(20));
                                continue;
                        }
                        std::string nonce = j.cb_prefix;
                        while (nonce.size() < NONCE_LEN) { nonce += "0123456789abcdef"[rng() & 15]; }
                        Launch const launch = MakeLaunch(j, nonce);

                        uint32_t found = NOT_FOUND;
                        cur(cudaMemcpy(found_dev[dev_id], &found, sizeof(found), cudaMemcpyHostToDevice));
                        if (j.new_pow) {
                                heavy3_blake2b<<<N_BLOCKS, N_THREADS_PER_BLOCK>>>(launch, map_dev[dev_id], found_dev[dev_id]);
                        }
                        else {
                                heavy3_sha224<<<N_BLOCKS, N_THREADS_PER_BLOCK>>>(launch, map_dev[dev_id], found_dev[dev_id]);
                        }
                        cur(cudaDeviceSynchronize());
                        cur(cudaMemcpy(&found, found_dev[dev_id], sizeof(found), cudaMemcpyDeviceToHost));
                        n_hashes_executed += N_THREADS;

                        if (found != NOT_FOUND) {
                                std::lock_guard<std::mutex> lock(mtx_found);
                                if (valid_nonces.size() < 10000000) {   // nobody is reading them
                                        valid_nonces += NonceFromThreadId(nonce, found) + " " + j.blockhash + "\n";
                                }
                        }
                }
        }
        catch (const std::exception& e) {
                std::lock_guard<std::mutex> lock(mtx_job);
                error = "CUDA device " + std::to_string(dev_id) + " failed: " + e.what();
                n_failed++;
                std::cerr << error << std::endl;
        }
}
