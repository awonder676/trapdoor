#ifndef TRAPDOOR_DATAGEN_H_INCLUDED
#define TRAPDOOR_DATAGEN_H_INCLUDED

#include <cstdint>
#include <sstream>

namespace Stockfish::TrapdoorDatagen {

// Compact 32-byte little-endian training sample for Trapdoor NNUE.
// Piece nibble encoding (in LSB order of occ): (black ? 6 : 0) + ptIdx
// where ptIdx: PAWN=0, KNIGHT=1, BISHOP=2, ROOK=3, QUEEN=4, KING=5.
struct TrapdoorSample {
    uint64_t occ;      // 8B: occupied squares bitboard
    uint8_t  pcs[16];  // 16B: packed 4-bit piece nibbles (low nibble = even idx, high = odd idx)
    int16_t  score;    // 2B: White-POV search score in centipawns, clamped [-30000, 30000]
    uint8_t  stm;      // 1B: 0 = WHITE, 1 = BLACK
    uint8_t  left;     // 1B: plies_to_drop() in [0..24]
    uint8_t  wdl;      // 1B: final game outcome White POV (0=Black win, 1=Draw, 2=White win)
    uint8_t  phase;    // 1B: bit0 = quiet, bit1 = any_castling
    uint8_t  wk_sq;    // 1B: White king square (0..63)
    uint8_t  bk_sq;    // 1B: Black king square (0..63)
};
static_assert(sizeof(TrapdoorSample) == 32, "TrapdoorSample must be 32 bytes");

void run_datagen(std::istringstream& is);

}  // namespace Stockfish::TrapdoorDatagen

#endif  // TRAPDOOR_DATAGEN_H_INCLUDED
