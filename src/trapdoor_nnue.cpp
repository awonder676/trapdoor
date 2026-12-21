#include "trapdoor_nnue.h"

#include <algorithm>
#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#include "misc.h"
#include "position.h"

namespace Stockfish::TrapdoorNNUE {

Net BeforeNet;
Net SixNet;

namespace {

bool load_net(Net& net, const std::string& path, const char* label) {
    if (path.empty() || path == "<empty>")
    {
        net.unload();
        sync_cout << "info string " << label << " unloaded (classical eval active)" << sync_endl;
        return true;
    }

    FILE* fp = std::fopen(path.c_str(), "rb");
    if (!fp)
    {
        sync_cout << "info string " << label << " failed to open: " << path << sync_endl;
        return false;
    }

    char     magic[8];
    uint32_t hdr[6];
    if (std::fread(magic, 1, 8, fp) != 8 || std::memcmp(magic, "TDNN0001", 8) != 0
        || std::fread(hdr, sizeof(uint32_t), 6, fp) != 6)
    {
        std::fclose(fp);
        sync_cout << "info string " << label << " invalid header/magic: " << path << sync_endl;
        return false;
    }

    uint32_t target_id   = hdr[0];
    uint32_t L1          = hdr[1];
    uint32_t num_buckets = hdr[2];
    uint32_t qa          = hdr[3];
    uint32_t qb          = hdr[4];
    uint32_t scale       = hdr[5];

    if (target_id > 2 || L1 == 0 || L1 > uint32_t(MAX_L1) || (L1 % 16) != 0
        || num_buckets == 0 || num_buckets > uint32_t(MAX_BUCKETS)
        || qa == 0 || qa > 32767 || qb == 0 || scale == 0)
    {
        std::fclose(fp);
        sync_cout << "info string " << label << " unsupported dimensions in: " << path
                  << " (L1=" << L1 << " buckets=" << num_buckets << " qa=" << qa
                  << " qb=" << qb << " scale=" << scale << ")" << sync_endl;
        return false;
    }

    const size_t n_ft_w  = size_t(FEAT_NB) * L1;
    const size_t n_ft_b  = size_t(L1);
    const size_t n_out_w = size_t(num_buckets) * 2 * L1;
    const size_t n_out_b = size_t(num_buckets);

    bool ok = (std::fread(net.ft_w, sizeof(int16_t), n_ft_w, fp) == n_ft_w)
           && (std::fread(net.ft_b, sizeof(int16_t), n_ft_b, fp) == n_ft_b)
           && (std::fread(net.out_w, sizeof(int16_t), n_out_w, fp) == n_out_w)
           && (std::fread(net.out_b, sizeof(int32_t), n_out_b, fp) == n_out_b);

    // Ensure no trailing garbage bytes indicate a mismatched format.
    int extra = std::fgetc(fp);
    std::fclose(fp);

    if (!ok || extra != EOF)
    {
        net.unload();
        sync_cout << "info string " << label << " truncated or corrupted file: " << path
                  << sync_endl;
        return false;
    }

    int max_out = 0;
    for (size_t i = 0; i < n_out_w; ++i)
        max_out = std::max(max_out, std::abs(int(net.out_w[i])));

    net.loaded      = true;
    net.fast_dot    = max_out <= 127 && qa <= 255;
    net.target_id   = int(target_id);
    net.L1          = int(L1);
    net.num_buckets = int(num_buckets);
    net.qa          = int(qa);
    net.qb          = int(qb);
    net.scale       = int(scale);
    net.path        = path;
    ++net.epoch;

    sync_cout << "info string " << label << " loaded: " << path
              << " (target=" << net.target_id << " L1=" << net.L1
              << " buckets=" << net.num_buckets << " qa=" << net.qa
              << " qb=" << net.qb << " scale=" << net.scale
              << (net.fast_dot ? " fast_dot=on" : " fast_dot=off (max |out_w| > 127)") << ")" << sync_endl;
    return true;
}

inline int compute_bucket(const Net& net, const Position& pos) {
    if (net.target_id == 1)
    {
        if (net.num_buckets <= 1)
            return 0;
        int pc  = pos.count<ALL_PIECES>();
        int raw = (pc - 2) * net.num_buckets / 30;
        return std::clamp(raw, 0, net.num_buckets - 1);
    }
    int left = pos.plies_to_drop();
    int raw  = (net.target_id == 0) ? (left - 1) : left;
    return std::clamp(raw, 0, net.num_buckets - 1);
}

inline void recompute_acc(const Net& net, const Position& pos, int16_t* accW, int16_t* accB) {
    const int L1 = net.L1;
    std::memcpy(accW, net.ft_b, size_t(L1) * sizeof(int16_t));
    std::memcpy(accB, net.ft_b, size_t(L1) * sizeof(int16_t));
    for (Bitboard b = pos.pieces(WHITE) | pos.pieces(BLACK); b;)
    {
        Square s  = pop_lsb(b);
        Piece  pc = pos.piece_on(s);
        addN(accW, net.ft_w + size_t(feat_w(pc, s)) * L1, L1);
        addN(accB, net.ft_w + size_t(feat_b(pc, s)) * L1, L1);
    }
}

int eval_net(const Net& net, const Position& pos, uint8_t expectedMode) {
    const int L1 = net.L1;

    alignas(32) int16_t tmpW[MAX_L1];
    alignas(32) int16_t tmpB[MAX_L1];
    const int16_t* accW;
    const int16_t* accB;

    if (pos.trapdoor_acc_mode() == expectedMode && pos.trapdoor_nnue_epoch() == net.epoch)
    {
        accW = pos.nnue_w();
        accB = pos.nnue_b();
#ifndef NDEBUG
        recompute_acc(net, pos, tmpW, tmpB);
        for (int i = 0; i < L1; ++i)
        {
            assert(accW[i] == tmpW[i]);
            assert(accB[i] == tmpB[i]);
        }
#endif
    }
    else
    {
        recompute_acc(net, pos, tmpW, tmpB);
        accW = tmpW;
        accB = tmpB;
    }

    const int16_t* stmAcc = (pos.side_to_move() == WHITE) ? accW : accB;
    const int16_t* oppAcc = (pos.side_to_move() == WHITE) ? accB : accW;

    const int      bucket = compute_bucket(net, pos);
    const int16_t* outW   = net.out_w + size_t(bucket) * 2 * L1;

    int64_t rawSum = net.fast_dot
                       ? screlu_dot_side_fast(stmAcc, outW, L1, net.qa)
                           + screlu_dot_side_fast(oppAcc, outW + L1, L1, net.qa)
                       : screlu_dot_side(stmAcc, outW, L1, net.qa)
                           + screlu_dot_side(oppAcc, outW + L1, L1, net.qa);
    rawSum += int64_t(net.out_b[bucket]);

#ifndef NDEBUG
    int64_t refSum = int64_t(net.out_b[bucket]);
    for (int i = 0; i < L1; ++i)
    {
        int64_t a = std::clamp(int(stmAcc[i]), 0, net.qa);
        refSum += a * a * int64_t(outW[i]);
    }
    for (int i = 0; i < L1; ++i)
    {
        int64_t a = std::clamp(int(oppAcc[i]), 0, net.qa);
        refSum += a * a * int64_t(outW[L1 + i]);
    }
    assert(rawSum == refSum);
#endif

    // rawSum * scale / (qa * qa * qb) is centipawns (100 = 1 pawn); convert to internal Value (PawnValueEg = 208).
    const int64_t num = rawSum * int64_t(net.scale) * int64_t(PawnValueEg);
    const int64_t den = int64_t(net.qa) * int64_t(net.qa) * int64_t(net.qb) * 100LL;
    return int(num / den);
}

}  // namespace

bool load_before(const std::string& path) { return load_net(BeforeNet, path, "BeforeNNUE"); }

bool load_six(const std::string& path) { return load_net(SixNet, path, "SixNNUE"); }

int64_t screlu_dot_side(const int16_t* acc, const int16_t* w, int n, int qa) {
#ifdef __AVX2__
    const __m128i zero  = _mm_setzero_si128();
    const __m128i cap   = _mm_set1_epi16(int16_t(qa));
    __m256i       sum64 = _mm256_setzero_si256();

    for (int i = 0; i < n; i += 8)
    {
        __m128i a16 = _mm_load_si128(reinterpret_cast<const __m128i*>(acc + i));
        a16         = _mm_min_epi16(_mm_max_epi16(a16, zero), cap);
        __m256i a32 = _mm256_cvtepi16_epi32(a16);
        __m256i sq  = _mm256_mullo_epi32(a32, a32);

        __m128i w16 = _mm_load_si128(reinterpret_cast<const __m128i*>(w + i));
        __m256i w32 = _mm256_cvtepi16_epi32(w16);

        // Exact 64-bit products for even and odd 32-bit lanes (overflow-free for full int16 weights).
        __m256i peven = _mm256_mul_epi32(sq, w32);
        __m256i podd  = _mm256_mul_epi32(_mm256_srli_epi64(sq, 32), _mm256_srli_epi64(w32, 32));
        sum64         = _mm256_add_epi64(sum64, _mm256_add_epi64(peven, podd));
    }

    alignas(32) int64_t lanes[4];
    _mm256_store_si256(reinterpret_cast<__m256i*>(lanes), sum64);
    return lanes[0] + lanes[1] + lanes[2] + lanes[3];
#else
    int64_t sum = 0;
    for (int i = 0; i < n; ++i)
    {
        int64_t a = std::clamp(int(acc[i]), 0, qa);
        sum += a * a * int64_t(w[i]);
    }
    return sum;
#endif
}

// Exact when |w| <= 127 and qa <= 255: a*w fits int16 (<= 32385) and each madd lane adds two
// products a*w*a <= 8.26e6, so 8 lanes x L1/16 steps stay far below INT32_MAX for L1 <= 512.
int64_t screlu_dot_side_fast(const int16_t* acc, const int16_t* w, int n, int qa) {
#ifdef __AVX2__
    const __m256i zero = _mm256_setzero_si256();
    const __m256i cap  = _mm256_set1_epi16(int16_t(qa));
    __m256i       sum  = _mm256_setzero_si256();
    for (int i = 0; i < n; i += 16)
    {
        __m256i a = _mm256_load_si256(reinterpret_cast<const __m256i*>(acc + i));
        a         = _mm256_min_epi16(_mm256_max_epi16(a, zero), cap);
        __m256i v = _mm256_load_si256(reinterpret_cast<const __m256i*>(w + i));
        sum       = _mm256_add_epi32(sum, _mm256_madd_epi16(_mm256_mullo_epi16(a, v), a));
    }
    __m128i s4 = _mm_add_epi32(_mm256_castsi256_si128(sum), _mm256_extracti128_si256(sum, 1));
    s4         = _mm_add_epi32(s4, _mm_shuffle_epi32(s4, _MM_SHUFFLE(1, 0, 3, 2)));
    s4         = _mm_add_epi32(s4, _mm_shuffle_epi32(s4, _MM_SHUFFLE(2, 3, 0, 1)));
    return int64_t(_mm_cvtsi128_si32(s4));
#else
    return screlu_dot_side(acc, w, n, qa);
#endif
}

int evaluate_before(const Position& pos) { return eval_net(BeforeNet, pos, 3); }

int evaluate_six(const Position& pos) { return eval_net(SixNet, pos, 4); }

}  // namespace Stockfish::TrapdoorNNUE
