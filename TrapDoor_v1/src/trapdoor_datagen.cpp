#include "trapdoor_datagen.h"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <iostream>
#include <random>
#include <string>
#include <vector>

#include "bitboard.h"
#include "misc.h"
#include "movegen.h"
#include "position.h"
#include "search.h"
#include "thread.h"
#include "tt.h"
#include "types.h"
#include "uci.h"
#include "variant.h"

namespace Stockfish::TrapdoorDatagen {

namespace {

struct SilentGuard {
    bool prev;
    SilentGuard() : prev(Search::Silent) { Search::Silent = true; }
    ~SilentGuard() { Search::Silent = prev; }
};

inline int piece_nibble(Piece pc) {
    PieceType pt = type_of(pc);
    int ptIdx = (pt == KING) ? 5 : int(pt) - 1;
    return (color_of(pc) == BLACK ? 6 : 0) + ptIdx;
}

inline int value_to_cp(Value v) {
    if (v >= VALUE_MATE_IN_MAX_PLY)
        return 30000;
    if (v <= VALUE_MATED_IN_MAX_PLY)
        return -30000;
    if (v >= VALUE_TB_WIN_IN_MAX_PLY)
        return 25000;
    if (v <= VALUE_TB_LOSS_IN_MAX_PLY)
        return -25000;
    int cp = int(v) * 100 / int(PawnValueEg);
    return std::clamp(cp, -30000, 30000);
}

TrapdoorSample pack_sample(const Position& pos, int score_w_cp, bool quiet) {
    TrapdoorSample s;
    std::memset(&s, 0, sizeof(s));
    // Note: pos.pieces() includes st->wallSquares (dropped rim squares), so union colors directly.
    Bitboard occ = pos.pieces(WHITE) | pos.pieces(BLACK);
    s.occ = occ;
    int idx = 0;
    for (Bitboard b = occ; b && idx < 32; ) {
        Square sq = pop_lsb(b);
        int nib = piece_nibble(pos.piece_on(sq)) & 0xF;
        if ((idx & 1) == 0)
            s.pcs[idx >> 1] = uint8_t(nib);
        else
            s.pcs[idx >> 1] |= uint8_t(nib << 4);
        ++idx;
    }
    s.score = int16_t(std::clamp(score_w_cp, -30000, 30000));
    s.stm   = uint8_t(pos.side_to_move() == BLACK ? 1 : 0);
    s.left  = uint8_t(std::min(24, pos.plies_to_drop()));
    s.wdl   = 1;
    s.phase = uint8_t((quiet ? 1 : 0) | (pos.can_castle(ANY_CASTLING) ? 2 : 0));
    s.wk_sq = pos.count<KING>(WHITE) ? uint8_t(pos.square<KING>(WHITE)) : 255;
    s.bk_sq = pos.count<KING>(BLACK) ? uint8_t(pos.square<KING>(BLACK)) : 255;
    return s;
}

bool check_terminal(const Position& pos, uint8_t& wdl_out) {
    Value res = VALUE_DRAW;
    if (pos.is_immediate_game_end(res)) {
        Value wres = (pos.side_to_move() == BLACK) ? -res : res;
        wdl_out = (wres > 0) ? 2 : (wres < 0 ? 0 : 1);
        return true;
    }
    MoveList<LEGAL> moves(pos);
    if (!moves.size()) {
        res = pos.checkers() ? pos.checkmate_value() : pos.stalemate_value();
        Value wres = (pos.side_to_move() == BLACK) ? -res : res;
        wdl_out = (wres > 0) ? 2 : (wres < 0 ? 0 : 1);
        return true;
    }
    if (pos.is_optional_game_end(res)) {
        Value wres = (pos.side_to_move() == BLACK) ? -res : res;
        wdl_out = (wres > 0) ? 2 : (wres < 0 ? 0 : 1);
        return true;
    }
    return false;
}

}  // namespace

void run_datagen(std::istringstream& is) {
    std::string outPath;
    uint64_t    targetPositions = 100000;
    int64_t     nodesPerMove    = 5000;
    uint64_t    seed            = 1;
    int         hashMb          = 1;
    int         randPlies       = 6;
    std::string mode            = "both";

    std::string tok;
    while (is >> tok) {
        if (tok == "out") is >> outPath;
        else if (tok == "positions") is >> targetPositions;
        else if (tok == "nodes") is >> nodesPerMove;
        else if (tok == "seed") is >> seed;
        else if (tok == "hash") is >> hashMb;
        else if (tok == "randplies") is >> randPlies;
        else if (tok == "mode") is >> mode;
    }

    if (outPath.empty()) {
        sync_cout << "datagen error: missing 'out <path>'" << sync_endl;
        return;
    }
    if (mode != "predrop" && mode != "early" && mode != "both" && mode != "postdrop") {
        sync_cout << "datagen error: mode must be predrop, early, both, or postdrop" << sync_endl;
        return;
    }

    auto varIt = variants.find("trapdoor");
    if (varIt == variants.end()) {
        sync_cout << "datagen error: trapdoor variant not found" << sync_endl;
        return;
    }
    const Variant* trapVar = varIt->second;

    FILE* fp = std::fopen(outPath.c_str(), "wb");
    if (!fp) {
        sync_cout << "datagen error: failed to open output file: " << outPath << sync_endl;
        return;
    }

    // Configure single-threaded clean search environment
    Options["UCI_Variant"] = std::string("trapdoor");
    Options["Threads"]     = 1;
    Options["Hash"]        = hashMb;
    Options["MultiPV"]     = 1;
    SilentGuard silentGuard;

    std::mt19937_64 rng(seed);
    uint64_t        games       = 0;
    uint64_t        discarded   = 0;
    uint64_t        written     = 0;
    uint64_t        preCount    = 0;
    uint64_t        postCount   = 0;
    uint64_t        winsW       = 0, draws = 0, winsB = 0;

    auto t0 = std::chrono::steady_clock::now();
    std::vector<Move>           gameMoves;
    std::vector<TrapdoorSample> buf;
    gameMoves.reserve(256);
    buf.reserve(96);

    // Clear TT & histories once upfront; reuse TT via new_search() between games to avoid memset thrashing.
    Search::clear();

    while (written < targetPositions) {
        if (games > 0 && games % 256 == 0)
            Search::clear();
        else
            TT.new_search();
        gameMoves.clear();
        buf.clear();

        // Build position from startpos with randomized opening plies
        StateListPtr states(new std::deque<StateInfo>(1));
        Position     pos;
        pos.set(trapVar, trapVar->startFen, false, &states->back(), Threads.main());

        int rTarget = 0;
        if (randPlies > 0) {
            // Mix 20% low-ply starts (1..3) so Moves 1-2 (left=21..23) get real training coverage,
            // and 80% standard [randPlies-2, randPlies+2] starts for broad board diversity.
            if (std::uniform_int_distribution<int>(0, 4)(rng) == 0) {
                int hiLow = std::min(3, randPlies);
                rTarget = std::uniform_int_distribution<int>(1, std::max(1, hiLow))(rng);
            } else {
                int lo = std::max(2, randPlies - 2);
                int hi = randPlies + 2;
                rTarget = std::uniform_int_distribution<int>(lo, hi)(rng);
            }
        }

        bool badStart = false;
        int  rPlayed  = 0;
        while (rPlayed < rTarget) {
            uint8_t dummyWdl = 1;
            if (check_terminal(pos, dummyWdl)) {
                badStart = true;
                break;
            }
            MoveList<LEGAL> moves(pos);
            if (!moves.size()) {
                badStart = true;
                break;
            }
            std::uniform_int_distribution<size_t> mdist(0, moves.size() - 1);
            Move m = (moves.begin() + mdist(rng))->move;
            bool isFreePromo = pos.free_promotions() && type_of(m) == PROMOTION && from_sq(m) == to_sq(m);
            gameMoves.push_back(m);
            states->emplace_back();
            pos.do_move(m, states->back());
            if (!isFreePromo)
                ++rPlayed;
        }
        if (badStart) {
            ++discarded;
            continue;
        }

        uint8_t finalWdl     = 1;
        bool    decided      = false;
        bool    firstSearch  = true;
        int     plies        = rPlayed;
        int     mateStreakW  = 0, mateStreakB = 0;
        int     winStreakW   = 0, winStreakB = 0;
        int     drawStreak   = 0;
        int     preSamples   = 0, postSamples = 0;
        bool    seenDrop     = false;

        while (plies < 240) {
            if (check_terminal(pos, finalWdl)) {
                decided = true;
                break;
            }

            const int left = pos.plies_to_drop();
            const bool firstPostDrop = (!seenDrop && left == 0);
            if (firstPostDrop)
                seenDrop = true;

            // Replay fresh StateListPtr for start_thinking (it takes ownership of searchStates)
            StateListPtr searchStates(new std::deque<StateInfo>(1));
            Position     searchPos;
            searchPos.set(trapVar, trapVar->startFen, false, &searchStates->back(), Threads.main());
            for (Move m : gameMoves) {
                searchStates->emplace_back();
                searchPos.do_move(m, searchStates->back());
            }

            Search::LimitsType limits;
            limits.nodes     = nodesPerMove;
            limits.startTime = now();

            Threads.start_thinking(searchPos, searchStates, limits);
            Threads.main()->wait_for_search_finished();

            if (Threads.main()->rootMoves.empty() || Threads.main()->rootMoves[0].pv.empty()) {
                badStart = true;
                break;
            }

            Move  bestMove  = Threads.main()->rootMoves[0].pv[0];
            Value bestValue = Threads.main()->rootMoves[0].score;
            int   cpStm     = value_to_cp(bestValue);
            int   cpWhite   = (pos.side_to_move() == WHITE) ? cpStm : -cpStm;

            // Discard wildly lopsided random openings immediately
            if (firstSearch) {
                firstSearch = false;
                if (std::abs(cpWhite) > 600) {
                    badStart = true;
                    break;
                }
            }

            // Record quiet, non-tactical positions
            bool quiet = !pos.checkers() && !pos.capture_or_promotion(bestMove) && !pos.free_promotions();
            if (quiet && std::abs(cpWhite) < 3000) {
                bool keep = (mode == "both" && plies <= 80)
                         || (mode == "early" && plies <= 40)
                         || (mode == "predrop" && left > 0)
                         || (mode == "postdrop" && left == 0 && plies <= 80);
                if (keep) {
                    buf.push_back(pack_sample(pos, cpWhite, true));
                    if (left > 0) ++preSamples;
                    else ++postSamples;
                }
            }

            // Fast accurate adjudication
            if (left > 0) {
                if (cpWhite >= 29000) { ++mateStreakW; mateStreakB = 0; }
                else if (cpWhite <= -29000) { ++mateStreakB; mateStreakW = 0; }
                else { mateStreakW = mateStreakB = 0; }
                if (mateStreakW >= 2) { finalWdl = 2; decided = true; break; }
                if (mateStreakB >= 2) { finalWdl = 0; decided = true; break; }
            } else {
                // Instant 3-man DTM tablebase / mate cutoff post-drop
                if (std::abs(bestValue) >= VALUE_TB_WIN_IN_MAX_PLY) {
                    finalWdl = (cpWhite > 0) ? 2 : 0;
                    decided  = true;
                    break;
                }
                if (mode == "predrop" || mode == "early") {
                    // First post-drop eval >= 300cp converts ~100% of the time in Trapdoor.
                    if (firstPostDrop && std::abs(cpWhite) >= 300) {
                        finalWdl = (cpWhite > 0) ? 2 : 0;
                        decided  = true;
                        break;
                    }
                    if (cpWhite >= 400) { ++winStreakW; winStreakB = 0; drawStreak = 0; }
                    else if (cpWhite <= -400) { ++winStreakB; winStreakW = 0; drawStreak = 0; }
                    else {
                        winStreakW = winStreakB = 0;
                        if (plies >= 38 && std::abs(cpWhite) <= 20) ++drawStreak;
                        else drawStreak = 0;
                    }
                    if (winStreakW >= 2) { finalWdl = 2; decided = true; break; }
                    if (winStreakB >= 2) { finalWdl = 0; decided = true; break; }
                    if (drawStreak >= 6) { finalWdl = 1; decided = true; break; }
                } else {
                    if (cpWhite >= 500) { ++winStreakW; winStreakB = 0; drawStreak = 0; }
                    else if (cpWhite <= -500) { ++winStreakB; winStreakW = 0; drawStreak = 0; }
                    else {
                        winStreakW = winStreakB = 0;
                        if (plies >= 44 && std::abs(cpWhite) <= 15) ++drawStreak;
                        else drawStreak = 0;
                    }
                    if (winStreakW >= 4) { finalWdl = 2; decided = true; break; }
                    if (winStreakB >= 4) { finalWdl = 0; decided = true; break; }
                    if (drawStreak >= 8) { finalWdl = 1; decided = true; break; }
                }
            }

            bool isFreePromo = pos.free_promotions() && type_of(bestMove) == PROMOTION && from_sq(bestMove) == to_sq(bestMove);
            gameMoves.push_back(bestMove);
            states->emplace_back();
            pos.do_move(bestMove, states->back());
            if (!isFreePromo)
                ++plies;
        }

        if (badStart || buf.empty()) {
            ++discarded;
            continue;
        }
        if (!decided)
            finalWdl = 1;

        // Backfill exact/adjudicated game outcome & write shard
        for (TrapdoorSample& s : buf)
            s.wdl = finalWdl;

        size_t toWrite = buf.size();
        if (written + toWrite > targetPositions)
            toWrite = size_t(targetPositions - written);

        if (std::fwrite(buf.data(), sizeof(TrapdoorSample), toWrite, fp) != toWrite) {
            sync_cout << "datagen error: fwrite failed on " << outPath << sync_endl;
            break;
        }

        written += toWrite;
        // Scale pre/post counts proportionally if truncated at final game
        if (toWrite == buf.size()) {
            preCount  += uint64_t(preSamples);
            postCount += uint64_t(postSamples);
        } else {
            for (size_t i = 0; i < toWrite; ++i) {
                if (buf[i].left > 0) ++preCount;
                else ++postCount;
            }
        }
        ++games;
        if (finalWdl == 2) ++winsW;
        else if (finalWdl == 0) ++winsB;
        else ++draws;

        if (games % 25 == 0 || written >= targetPositions) {
            std::fflush(fp);
            double elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
            uint64_t rate = elapsed > 0.001 ? uint64_t(double(written) / elapsed) : 0;
            sync_cout << "datagen progress"
                      << " games=" << games
                      << " discarded=" << discarded
                      << " positions=" << written
                      << " pre=" << preCount
                      << " post=" << postCount
                      << " pos_per_s=" << rate
                      << " w=" << winsW
                      << " d=" << draws
                      << " l=" << winsB
                      << " elapsed=" << int(elapsed) << "s"
                      << sync_endl;
        }
    }

    std::fflush(fp);
    std::fclose(fp);
    double elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
    sync_cout << "datagen done"
              << " out=" << outPath
              << " games=" << games
              << " positions=" << written
              << " pre=" << preCount
              << " post=" << postCount
              << " w=" << winsW
              << " d=" << draws
              << " l=" << winsB
              << " elapsed=" << int(elapsed) << "s"
              << sync_endl;
}

}  // namespace Stockfish::TrapdoorDatagen
