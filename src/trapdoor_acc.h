#ifndef TRAPDOOR_ACC_H_INCLUDED
#define TRAPDOOR_ACC_H_INCLUDED

#include <algorithm>
#include <cstdint>
#include <cstring>
#ifdef __AVX2__
#include <immintrin.h>
#endif

#include "trapdoor_weights.h"
#include "types.h"

namespace Stockfish::TrapdoorAcc {

static_assert(TrapdoorWeights::Before::Width == 32, "Expected Before::Width == 32");
static_assert(TrapdoorWeights::Six::Width == 12, "Expected Six::Width == 12");

inline int before_index_w(Piece pc, Square s) {
    int pt  = type_of(pc) == KING ? 5 : int(type_of(pc)) - 1;
    int idx = 8 * int(rank_of(s)) + int(file_of(s));
    return (int(color_of(pc)) * 6 + pt) * 64 + idx;
}

inline int before_index_b(Piece pc, Square s) {
    int pt  = type_of(pc) == KING ? 5 : int(type_of(pc)) - 1;
    int idx = 8 * int(rank_of(s)) + int(file_of(s));
    return (int(~color_of(pc)) * 6 + pt) * 64 + (idx ^ 56);
}

inline void add32(int16_t* dst, const int16_t* src) {
#ifdef __AVX2__
    __m256i d0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst));
    __m256i d1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + 16));
    __m256i s0 = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(src));
    __m256i s1 = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(src + 16));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst), _mm256_add_epi16(d0, s0));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst + 16), _mm256_add_epi16(d1, s1));
#else
    for (int i = 0; i < 32; ++i)
        dst[i] += src[i];
#endif
}

inline void sub32(int16_t* dst, const int16_t* src) {
#ifdef __AVX2__
    __m256i d0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst));
    __m256i d1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + 16));
    __m256i s0 = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(src));
    __m256i s1 = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(src + 16));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst), _mm256_sub_epi16(d0, s0));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst + 16), _mm256_sub_epi16(d1, s1));
#else
    for (int i = 0; i < 32; ++i)
        dst[i] -= src[i];
#endif
}

inline void move32(int16_t* dst, const int16_t* subRow, const int16_t* addRow) {
#ifdef __AVX2__
    __m256i d0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst));
    __m256i d1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + 16));
    __m256i s0 = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(subRow));
    __m256i s1 = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(subRow + 16));
    __m256i a0 = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(addRow));
    __m256i a1 = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(addRow + 16));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst), _mm256_add_epi16(_mm256_sub_epi16(d0, s0), a0));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst + 16), _mm256_add_epi16(_mm256_sub_epi16(d1, s1), a1));
#else
    for (int i = 0; i < 32; ++i)
        dst[i] += addRow[i] - subRow[i];
#endif
}

inline void add32_into(int16_t* dst, const int16_t* a, const int16_t* b) {
#ifdef __AVX2__
    __m256i a0 = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(a));
    __m256i a1 = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(a + 16));
    __m256i b0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(b));
    __m256i b1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(b + 16));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst), _mm256_add_epi16(a0, b0));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst + 16), _mm256_add_epi16(a1, b1));
#else
    for (int i = 0; i < 32; ++i)
        dst[i] = int16_t(a[i] + b[i]);
#endif
}

inline void add48(int16_t* dst, const int16_t* src) {
#ifdef __AVX2__
    __m256i d0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst));
    __m256i d1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + 16));
    __m256i d2 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + 32));
    __m256i s0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(src));
    __m256i s1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(src + 16));
    __m256i s2 = _mm256_load_si256(reinterpret_cast<const __m256i*>(src + 32));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst), _mm256_add_epi16(d0, s0));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst + 16), _mm256_add_epi16(d1, s1));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst + 32), _mm256_add_epi16(d2, s2));
#else
    for (int i = 0; i < 48; ++i)
        dst[i] += src[i];
#endif
}

inline void sub48(int16_t* dst, const int16_t* src) {
#ifdef __AVX2__
    __m256i d0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst));
    __m256i d1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + 16));
    __m256i d2 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + 32));
    __m256i s0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(src));
    __m256i s1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(src + 16));
    __m256i s2 = _mm256_load_si256(reinterpret_cast<const __m256i*>(src + 32));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst), _mm256_sub_epi16(d0, s0));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst + 16), _mm256_sub_epi16(d1, s1));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst + 32), _mm256_sub_epi16(d2, s2));
#else
    for (int i = 0; i < 48; ++i)
        dst[i] -= src[i];
#endif
}

inline void move48(int16_t* dst, const int16_t* subRow, const int16_t* addRow) {
#ifdef __AVX2__
    __m256i d0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst));
    __m256i d1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + 16));
    __m256i d2 = _mm256_load_si256(reinterpret_cast<const __m256i*>(dst + 32));
    __m256i s0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(subRow));
    __m256i s1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(subRow + 16));
    __m256i s2 = _mm256_load_si256(reinterpret_cast<const __m256i*>(subRow + 32));
    __m256i a0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(addRow));
    __m256i a1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(addRow + 16));
    __m256i a2 = _mm256_load_si256(reinterpret_cast<const __m256i*>(addRow + 32));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst), _mm256_add_epi16(_mm256_sub_epi16(d0, s0), a0));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst + 16), _mm256_add_epi16(_mm256_sub_epi16(d1, s1), a1));
    _mm256_store_si256(reinterpret_cast<__m256i*>(dst + 32), _mm256_add_epi16(_mm256_sub_epi16(d2, s2), a2));
#else
    for (int i = 0; i < 48; ++i)
        dst[i] += addRow[i] - subRow[i];
#endif
}

namespace Six {
using namespace TrapdoorWeights::Six;

struct alignas(32) Block {
    int16_t v[4 * Width];
};

// All four perspectives become a single contiguous add per piece.
struct Table {
    uint16_t index[PIECE_NB][SQUARE_NB] = {};
    Block    pieces[432]                = {};
    Block    bias                       = {};
    Block    head                       = {};
    constexpr Table() {
        for (int j = 0; j < 4 * Width; ++j)
        {
            bias.v[j] = Bias[j % Width];
            head.v[j] = j < 2 * Width ? Head[j % Width] : -Head[j % Width];
        }
        for (int k = 0; k < 432; ++k)
        {
            int   other = (k / 36 + 6) % 12 * 36;
            int   r = k % 36 / 6, f = k % 6;
            int   p = k / 36;
            Piece pc = make_piece(p < 6 ? WHITE : BLACK, p % 6 == 5 ? KING : PieceType(p % 6 + 1));
            index[pc][make_square(File(f + 1), Rank(r + 1))] = uint16_t(k);
            for (int i = 0; i < Width; ++i)
            {
                pieces[k].v[i]             = Weights[k][i];
                pieces[k].v[Width + i]     = Weights[k - f + 5 - f][i];
                pieces[k].v[2 * Width + i] = Weights[other + 6 * (5 - r) + f][i];
                pieces[k].v[3 * Width + i] = Weights[other + 6 * (5 - r) + 5 - f][i];
            }
        }
    }
};

inline constexpr Table Lookup;

}  // namespace Six

inline int screlu_dot_before(const int16_t* white, const int16_t* black, const int16_t* head) {
#ifdef __AVX2__
    const __m256i zero = _mm256_setzero_si256();
    const __m256i cap  = _mm256_set1_epi16(256);
    __m256i       acc  = _mm256_setzero_si256();
    for (int i = 0; i < 32; i += 16)
    {
        __m256i w = _mm256_min_epi16(_mm256_max_epi16(_mm256_load_si256(reinterpret_cast<const __m256i*>(white + i)), zero), cap);
        __m256i b = _mm256_min_epi16(_mm256_max_epi16(_mm256_load_si256(reinterpret_cast<const __m256i*>(black + i)), zero), cap);
        __m256i h = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(head + i));

        __m256i wlo = _mm256_cvtepi16_epi32(_mm256_castsi256_si128(w));
        __m256i blo = _mm256_cvtepi16_epi32(_mm256_castsi256_si128(b));
        __m256i hlo = _mm256_cvtepi16_epi32(_mm256_castsi256_si128(h));
        __m256i dlo = _mm256_sub_epi32(_mm256_mullo_epi32(wlo, wlo), _mm256_mullo_epi32(blo, blo));
        acc         = _mm256_add_epi32(acc, _mm256_mullo_epi32(dlo, hlo));

        __m256i whi = _mm256_cvtepi16_epi32(_mm256_extracti128_si256(w, 1));
        __m256i bhi = _mm256_cvtepi16_epi32(_mm256_extracti128_si256(b, 1));
        __m256i hhi = _mm256_cvtepi16_epi32(_mm256_extracti128_si256(h, 1));
        __m256i dhi = _mm256_sub_epi32(_mm256_mullo_epi32(whi, whi), _mm256_mullo_epi32(bhi, bhi));
        acc         = _mm256_add_epi32(acc, _mm256_mullo_epi32(dhi, hhi));
    }
    __m128i lo   = _mm256_castsi256_si128(acc);
    __m128i hi   = _mm256_extracti128_si256(acc, 1);
    __m128i sum4 = _mm_add_epi32(lo, hi);
    __m128i sum2 = _mm_add_epi32(sum4, _mm_shuffle_epi32(sum4, _MM_SHUFFLE(1, 0, 3, 2)));
    __m128i sum1 = _mm_add_epi32(sum2, _mm_shuffle_epi32(sum2, _MM_SHUFFLE(2, 3, 0, 1)));
    return _mm_cvtsi128_si32(sum1);
#else
    int sum = 0;
    for (int i = 0; i < 32; ++i)
    {
        int w = std::clamp<int>(white[i], 0, 256);
        int b = std::clamp<int>(black[i], 0, 256);
        sum += head[i] * (w * w - b * b);
    }
    return sum;
#endif
}

inline int screlu_dot_six(const int16_t* total, const int16_t* head) {
#ifdef __AVX2__
    const __m256i zero = _mm256_setzero_si256();
    const __m256i cap  = _mm256_set1_epi16(256);
    __m256i       acc  = _mm256_setzero_si256();
    for (int i = 0; i < 48; i += 16)
    {
        __m256i v = _mm256_min_epi16(_mm256_max_epi16(_mm256_load_si256(reinterpret_cast<const __m256i*>(total + i)), zero), cap);
        __m256i h = _mm256_load_si256(reinterpret_cast<const __m256i*>(head + i));

        __m256i vlo = _mm256_cvtepi16_epi32(_mm256_castsi256_si128(v));
        __m256i hlo = _mm256_cvtepi16_epi32(_mm256_castsi256_si128(h));
        acc         = _mm256_add_epi32(acc, _mm256_mullo_epi32(_mm256_mullo_epi32(vlo, vlo), hlo));

        __m256i vhi = _mm256_cvtepi16_epi32(_mm256_extracti128_si256(v, 1));
        __m256i hhi = _mm256_cvtepi16_epi32(_mm256_extracti128_si256(h, 1));
        acc         = _mm256_add_epi32(acc, _mm256_mullo_epi32(_mm256_mullo_epi32(vhi, vhi), hhi));
    }
    __m128i lo   = _mm256_castsi256_si128(acc);
    __m128i hi   = _mm256_extracti128_si256(acc, 1);
    __m128i sum4 = _mm_add_epi32(lo, hi);
    __m128i sum2 = _mm_add_epi32(sum4, _mm_shuffle_epi32(sum4, _MM_SHUFFLE(1, 0, 3, 2)));
    __m128i sum1 = _mm_add_epi32(sum2, _mm_shuffle_epi32(sum2, _MM_SHUFFLE(2, 3, 0, 1)));
    return _mm_cvtsi128_si32(sum1);
#else
    int sum = 0;
    for (int j = 0; j < 48; ++j)
    {
        int a = std::clamp<int>(total[j], 0, 256);
        sum += a * a * head[j];
    }
    return sum;
#endif
}

}  // namespace Stockfish::TrapdoorAcc

#endif  // #ifndef TRAPDOOR_ACC_H_INCLUDED
