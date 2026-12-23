/* A CPU stand-in for the few CUDA pieces gpuminer/bis.cu uses (tests/test_cuda_kernel.py): the kernel runs one
 * "thread" after the other. The test rewrites `kernel<<<blocks, threads>>>(` to `SHIM_LAUNCH(kernel, blocks,
 * threads, `, the one bit of CUDA syntax a C++ compiler cannot read. */
#ifndef SHIM_CUDA_RUNTIME_H
#define SHIM_CUDA_RUNTIME_H
#include <cstdint>
#include <cstdlib>
#include <cstring>

#define __device__
#define __host__
#define __global__
#define __constant__
#define __forceinline__ inline __attribute__((always_inline))

struct shim_dim { uint32_t x; };
static thread_local shim_dim blockIdx, blockDim, threadIdx;

#define SHIM_LAUNCH(kernel, blocks, threads, ...) \
        do { blockDim.x = (threads); \
             for (blockIdx.x = 0; blockIdx.x < (uint32_t)(blocks); blockIdx.x++) \
                     for (threadIdx.x = 0; threadIdx.x < (uint32_t)(threads); threadIdx.x++) kernel(__VA_ARGS__); } while (0)

typedef int cudaError_t;
enum { cudaSuccess = 0, cudaErrorShim = 1 };
enum { cudaMemcpyHostToDevice, cudaMemcpyDeviceToHost };

extern int shim_devices;                /* what cudaGetDeviceCount reports */
extern int shim_fail;                   /* bit i: every later cudaDeviceSynchronize of device i fails */
static thread_local int shim_dev;

static inline const char* cudaGetErrorString(cudaError_t) { return "shim error"; }
static inline cudaError_t cudaGetDeviceCount(int* n) { *n = shim_devices; return cudaSuccess; }
static inline cudaError_t cudaSetDevice(int d) { shim_dev = d; return cudaSuccess; }
static inline cudaError_t cudaMalloc(void** p, size_t n) { *p = malloc(n); return *p ? cudaSuccess : cudaErrorShim; }
static inline cudaError_t cudaFree(void* p) { free(p); return cudaSuccess; }
static inline cudaError_t cudaMemcpy(void* d, const void* s, size_t n, int) { memcpy(d, s, n); return cudaSuccess; }
static inline cudaError_t cudaDeviceSynchronize() { return (shim_fail >> shim_dev) & 1 ? cudaErrorShim : cudaSuccess; }
#endif
