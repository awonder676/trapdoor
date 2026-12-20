#ifndef TRAPDOOR_NNUE_H_INCLUDED
#define TRAPDOOR_NNUE_H_INCLUDED

#include <cstdint>
#include <string>

#ifdef __AVX2__
#include <immintrin.h>
#endif

#include "types.h"

namespace Stockfish {

class Position;

namespace TrapdoorNNUE {

constexpr int MAX_L1      = 512;
constexpr int MAX_BUCKETS = 25;
constexpr int FEAT_NB     = 768;

struct alignas(32) Net {
    alignas(32) int16_t ft_w[FEAT_NB * MAX_L1];
    alignas(32) int16_t ft_b[MAX_L1];
    alignas(32) int16_t out_w[MAX_BUCKETS * 2 * MAX_L1];
    alignas(32) int32_t out_b[MAX_BUCKETS];

    bool     loaded      = false;
    bool     fast_dot    = false;  // |out_w| <= 127 and qa <= 255: 16-bit madd SCReLU is exact
    int      target_id   = 0;
    int      L1          = 0;
    int      num_buckets = 0;
    int      qa          = 255;
    int      qb          = 64;
    int      scale       = 400;
    uint32_t epoch       = 0;
    std::string path;

    void unload() {
        loaded      = false;
        fast_dot    = false;
        target_id   = 0;
        L1          = 0;
        num_buckets = 0;
        qa          = 255;
        qb          = 64;
        scale       = 400;
        ++epoch;
        path.clear();
    }
};

extern Net BeforeNet;
extern Net SixNet;

bool load_before(const std::string& path);
bool load_six(const std::string& path);

inline int feat_w(Piece pc, Square s) {
    int pt  = type_of(pc) == KING ? 5 : int(type_of(pc)) - 1;
    int idx = 8 * int(rank_of(s)) + int(file_of(s));
    return (int(color_of(pc)) * 6 + pt) * 64 + idx;
}

inline int feat_b(Piece pc, Square s) {
    int pt  = type_of(pc) == KING ? 5 : int(type_of(pc)) - 1;
    int idx = 8 * int(rank_of(s)) + int(file_of(s));
    return (int(~color_of(pc)) * 6 + pt) * 64 + (idx ^ 56);
}

inline void addN(int16_t* dst, const int16_t* src, int n) {
#ifdef __AVX2__
    for (int i = 0; i < n; i += 16)
    {
        __m256i d = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + i));
        __m256i s = _mm256_load_si256(reinterpret_cast<const __m256i*>(src + i));
        _mm256_store_si256(reinterpret_cast<__m256i*>(dst + i), _mm256_add_epi16(d, s));
    }
#else
    for (int i = 0; i < n; ++i)
        dst[i] = int16_t(dst[i] + src[i]);
#endif
}

inline void subN(int16_t* dst, const int16_t* src, int n) {
#ifdef __AVX2__
    for (int i = 0; i < n; i += 16)
    {
        __m256i d = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + i));
        __m256i s = _mm256_load_si256(reinterpret_cast<const __m256i*>(src + i));
        _mm256_store_si256(reinterpret_cast<__m256i*>(dst + i), _mm256_sub_epi16(d, s));
    }
#else
    for (int i = 0; i < n; ++i)
        dst[i] = int16_t(dst[i] - src[i]);
#endif
}

inline void moveN(int16_t* dst, const int16_t* subRow, const int16_t* addRow, int n) {
#ifdef __AVX2__
    for (int i = 0; i < n; i += 16)
    {
        __m256i d = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + i));
        __m256i s = _mm256_load_si256(reinterpret_cast<const __m256i*>(subRow + i));
        __m256i a = _mm256_load_si256(reinterpret_cast<const __m256i*>(addRow + i));
        _mm256_store_si256(reinterpret_cast<__m256i*>(dst + i),
                           _mm256_add_epi16(_mm256_sub_epi16(d, s), a));
    }
#else
    for (int i = 0; i < n; ++i)
        dst[i] = int16_t(dst[i] - subRow[i] + addRow[i]);
#endif
}

int64_t screlu_dot_side(const int16_t* acc, const int16_t* w, int n, int qa);
int64_t screlu_dot_side_fast(const int16_t* acc, const int16_t* w, int n, int qa);

int evaluate_before(const Position& pos);
int evaluate_six(const Position& pos);

}  // namespace TrapdoorNNUE

}  // namespace Stockfish

#endif
