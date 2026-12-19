/*
  Stockfish, a UCI chess playing engine derived from Glaurung 2.1
  Copyright (C) 2004-2022 The Stockfish developers (see AUTHORS file)

  Stockfish is free software: you can redistribute it and/or modify
  it under the terms of the GNU General Public License as published by
  the Free Software Foundation, either version 3 of the License, or
  (at your option) any later version.

  Stockfish is distributed in the hope that it will be useful,
  but WITHOUT ANY WARRANTY; without even the implied warranty of
  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
  GNU General Public License for more details.

  You should have received a copy of the GNU General Public License
  along with this program.  If not, see <http://www.gnu.org/licenses/>.
*/

#include <cassert>
#include <vector>
#include <bitset>

#include "bitboard.h"
#include "types.h"

namespace Stockfish {

namespace {

// There are 24 possible pawn squares: files A to D and ranks from 2 to 7.
// Positions with the pawn on files E to H will be mirrored before probing.
constexpr unsigned MAX_INDEX = 2 * 24 * 64 * 64;  // stm * psq * wksq * bksq = 196608

std::bitset<MAX_INDEX> KPKBitbase;

// A KPK bitbase index is an integer in [0, IndexMax] range
//
// Information is mapped in a way that minimizes the number of iterations:
//
// bit  0- 5: white king square (from SQ_A1 to SQ_H8)
// bit  6-11: black king square (from SQ_A1 to SQ_H8)
// bit    12: side to move (WHITE or BLACK)
// bit 13-14: white pawn file (from FILE_A to FILE_D)
// bit 15-17: white pawn RANK_7 - rank (from RANK_7 - RANK_7 to RANK_7 - RANK_2)
unsigned index(Color stm, Square bksq, Square wksq, Square psq) {
    return int(wksq) | (bksq << 6) | (stm << 12) | (file_of(psq) << 13)
         | ((RANK_7 - rank_of(psq)) << 15);
}

enum Result {
    INVALID = 0,
    UNKNOWN = 1,
    DRAW    = 2,
    WIN     = 4
};

Result& operator|=(Result& r, Result v) { return r = Result(r | v); }

struct KPKPosition {
    KPKPosition() = default;
    explicit KPKPosition(unsigned idx);
    operator Result() const { return result; }
    Result classify(const std::vector<KPKPosition>& db);

    Color  stm;
    Square ksq[COLOR_NB], psq;
    Result result;
};

}  // namespace

bool Bitbases::probe(Square wksq, Square wpsq, Square bksq, Color stm) {

    assert(file_of(wpsq) <= FILE_D);

    return KPKBitbase[index(stm, bksq, wksq, wpsq)];
}


void Bitbases::init() {

#ifdef LARGEBOARDS
    // Bitbases are not working for large-board version
    return;
#endif

    std::vector<KPKPosition> db(MAX_INDEX);
    unsigned                 idx, repeat = 1;

    // Initialize db with known win / draw positions
    for (idx = 0; idx < MAX_INDEX; ++idx)
        db[idx] = KPKPosition(idx);

    // Iterate through the positions until none of the unknown positions can be
    // changed to either wins or draws (15 cycles needed).
    while (repeat)
        for (repeat = idx = 0; idx < MAX_INDEX; ++idx)
            repeat |= (db[idx] == UNKNOWN && db[idx].classify(db) != UNKNOWN);

    // Fill the bitbase with the decisive results
    for (idx = 0; idx < MAX_INDEX; ++idx)
        if (db[idx] == WIN)
            KPKBitbase.set(idx);
}

namespace {

KPKPosition::KPKPosition(unsigned idx) {

    ksq[WHITE] = Square((idx >> 0) & 0x3F);
    ksq[BLACK] = Square((idx >> 6) & 0x3F);
    stm        = Color((idx >> 12) & 0x01);
    psq        = make_square(File((idx >> 13) & 0x3), Rank(RANK_7 - ((idx >> 15) & 0x7)));

    // Invalid if two pieces are on the same square or if a king can be captured
    if (distance(ksq[WHITE], ksq[BLACK]) <= 1 || ksq[WHITE] == psq || ksq[BLACK] == psq
        || (stm == WHITE && (pawn_attacks_bb(WHITE, psq) & ksq[BLACK])))
        result = INVALID;

    // Win if the pawn can be promoted without getting captured
    else if (stm == WHITE && rank_of(psq) == RANK_7 && ksq[WHITE] != psq + NORTH
             && (distance(ksq[BLACK], psq + NORTH) > 1 || (distance(ksq[WHITE], psq + NORTH) == 1)))
        result = WIN;

    // Draw if it is stalemate or the black king can capture the pawn
    else if (stm == BLACK
             && (!(attacks_bb<KING>(ksq[BLACK])
                   & ~(attacks_bb<KING>(ksq[WHITE]) | pawn_attacks_bb(WHITE, psq)))
                 || (attacks_bb<KING>(ksq[BLACK]) & ~attacks_bb<KING>(ksq[WHITE]) & psq)))
        result = DRAW;

    // Position will be classified later
    else
        result = UNKNOWN;
}

Result KPKPosition::classify(const std::vector<KPKPosition>& db) {

    // White to move: If one move leads to a position classified as WIN, the result
    // of the current position is WIN. If all moves lead to positions classified
    // as DRAW, the current position is classified as DRAW, otherwise the current
    // position is classified as UNKNOWN.
    //
    // Black to move: If one move leads to a position classified as DRAW, the result
    // of the current position is DRAW. If all moves lead to positions classified
    // as WIN, the position is classified as WIN, otherwise the current position is
    // classified as UNKNOWN.
    const Result Good = (stm == WHITE ? WIN : DRAW);
    const Result Bad  = (stm == WHITE ? DRAW : WIN);

    Result   r = INVALID;
    Bitboard b = attacks_bb<KING>(ksq[stm]);

    while (b)
        r |= stm == WHITE ? db[index(BLACK, ksq[BLACK], pop_lsb(b), psq)]
                          : db[index(WHITE, pop_lsb(b), ksq[WHITE], psq)];

    if (stm == WHITE)
    {
        if (rank_of(psq) < RANK_7)  // Single push
            r |= db[index(BLACK, ksq[BLACK], ksq[WHITE], psq + NORTH)];

        if (rank_of(psq) == RANK_2  // Double push
            && psq + NORTH != ksq[WHITE] && psq + NORTH != ksq[BLACK])
            r |= db[index(BLACK, ksq[BLACK], ksq[WHITE], psq + NORTH + NORTH)];
    }

    return result = r & Good ? Good : r & UNKNOWN ? UNKNOWN : Bad;
}

// KQK, KRK and KPK on b2..g7. The strong side always plays upwards.
// A distance of zero in the array means no forced mate, one means mate
// on the board. Build lazily on the first probe, once across all threads.
constexpr Bitboard Interior = (FileBBB | FileCBB | FileDBB | FileEBB | FileFBB | FileGBB)
                           & (Rank2BB | Rank3BB | Rank4BB | Rank5BB | Rank6BB | Rank7BB);
constexpr int TableSize = 3 * 2 * 36 * 36 * 36;

struct ThreeMan {
    Square strong, weak, man;
    PieceType pt;
    bool attacker;

    int id() const {
        auto cell = [](Square s) { return 6 * (rank_of(s) - RANK_2) + file_of(s) - FILE_B; };
        int kind = pt == PAWN ? 0 : pt == ROOK ? 1 : 2;
        return (((2 * kind + attacker) * 36 + cell(man)) * 36 + cell(strong)) * 36 + cell(weak);
    }

    Bitboard attacks() const {
        return pt == PAWN ? pawn_attacks_bb(WHITE, man)
             : pt == ROOK ? attacks_bb<ROOK>(man, square_bb(strong))
                          : attacks_bb<QUEEN>(man, square_bb(strong));
    }
};

struct TrapdoorTable {
    uint8_t distanceToMate[TableSize] = {};

    TrapdoorTable() {
        std::vector<uint8_t> remaining(TableSize);
        std::vector<ThreeMan> queue;
        // Seed all checkmates and count the defender's replies. Capturing
        // the last man is a permanent draw, so that reply never decrements.
        for (Bitboard a = Interior; a;)
        {
            Square strong = pop_lsb(a);
            Bitboard safe = Interior & ~attacks_bb<KING>(strong) & ~square_bb(strong);
            for (Bitboard b = safe; b;)
            {
                Square weak = pop_lsb(b);
                for (Bitboard c = Interior & ~(strong | weak); c;)
                {
                    Square man = pop_lsb(c);
                    for (PieceType pt : {PAWN, ROOK, QUEEN})
                    {
                        ThreeMan p{strong, weak, man, pt, false};
                        Bitboard attacks = p.attacks();
                        int replies = popcount(attacks_bb<KING>(weak) & safe & ~attacks);
                        remaining[p.id()] = uint8_t(replies);
                        if (!replies && (attacks & weak))
                        {
                            distanceToMate[p.id()] = 1;
                            queue.push_back(p);
                        }
                    }
                }
            }
        }

        // Reverse legal moves in breadth-first order. The attacker chooses
        // the shortest win, the defender must exhaust every possible reply.
        for (size_t i = 0; i < queue.size(); ++i)
        {
            const ThreeMan p = queue[i];
            const auto [strong, weak, man, pt, attacker] = p;
            auto visit = [&](ThreeMan prior) {
                int key = prior.id();
                if (distanceToMate[key])
                    return;
                if (prior.attacker && (prior.attacks() & prior.weak))
                    return;  // The defender could not have left its king in check.
                if (!prior.attacker && --remaining[key])
                    return;
                distanceToMate[key] = distanceToMate[p.id()] + 1;
                queue.push_back(prior);
            };
            Bitboard empty = Interior & ~(strong | weak | man);
            if (attacker)
            {
                for (Bitboard b = attacks_bb<KING>(weak) & empty & ~attacks_bb<KING>(strong); b;)
                    visit({strong, pop_lsb(b), man, pt, false});
                continue;
            }

            for (Bitboard b = attacks_bb<KING>(strong) & empty & ~attacks_bb<KING>(weak); b;)
                visit({pop_lsb(b), weak, man, pt, true});
            if (pt != PAWN)
            {
                Bitboard from = pt == ROOK ? attacks_bb<ROOK>(man, strong | weak)
                                           : attacks_bb<QUEEN>(man, strong | weak);
                for (Bitboard b = from & empty; b;)
                    visit({strong, weak, pop_lsb(b), pt, true});
            }
            // Reverse a promotion only from Q/R. Minor promotions draw.
            bool promotion = pt != PAWN && rank_of(man) == RANK_7;
            bool push = pt == PAWN && rank_of(man) != RANK_7;
            if ((promotion || push) && (empty & (man - NORTH)))
            {
                visit({strong, weak, man - NORTH, PAWN, true});
                if (rank_of(man) == RANK_4 && (empty & (man - 2 * NORTH)))
                    visit({strong, weak, man - 2 * NORTH, PAWN, true});
            }
        }
    }
};

}  // namespace

int Bitbases::trapdoor_dtm(Square strong, Square weak, Square man, PieceType pt, bool attacker) {
    assert(pt == PAWN || pt == ROOK || pt == QUEEN);
    static const TrapdoorTable table;
    return table.distanceToMate[ThreeMan{strong, weak, man, pt, attacker}.id()] - 1;
}

}  // namespace Stockfish
