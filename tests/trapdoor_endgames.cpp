// Verify every legal table entry by forward move generation. See trapdoor/README.md.
#include <algorithm>
#include <iostream>
#include "piece.h"
#include "position.h"
#include "uci.h"

using namespace Stockfish;

int main() {
    pieceMap.init();
    variants.init();
    UCI::init(Options);
    const Variant* v = variants.at("trapdoor");
    PSQT::init(v);
    Bitboards::init();
    Position::init();
    UCI::init_variant(v);
    const Bitboard inside = v->boardBB & ~TrapdoorRim;
    int checked = 0, wins = 0, longest = 0;
    for (Color strong : {WHITE, BLACK})
        for (Color stm : {WHITE, BLACK})
            for (PieceType pt : {PAWN, ROOK, QUEEN})
                for (Bitboard a = inside; a;)
                {
                    Square wk = pop_lsb(a);
                    for (Bitboard b = inside & ~attacks_bb<KING>(wk) & ~square_bb(wk); b;)
                    {
                        Square bk = pop_lsb(b);
                        for (Bitboard c = inside & ~(wk | bk); c;)
                        {
                            Square man = pop_lsb(c);
                            std::string fen;
                            for (Rank r = RANK_8; r >= RANK_1; --r)
                            {
                                if (r != RANK_8)
                                    fen += '/';
                                // Adjacent digits like "11" mean eleven files on large-board builds.
                                int empty = 0;
                                for (File f = FILE_A; f <= FILE_H; ++f)
                                {
                                    Square s = make_square(f, r);
                                    if (s != wk && s != bk && s != man)
                                    {
                                        ++empty;
                                        continue;
                                    }
                                    if (empty)
                                        fen += char('0' + empty);
                                    empty = 0;
                                    fen += s == wk ? 'K' : s == bk ? 'k'
                                         : v->pieceToChar[make_piece(strong, pt)];
                                }
                                if (empty)
                                    fen += char('0' + empty);
                            }
                            Position pos;
                            StateInfo st, next;
                            pos.set(v, fen + (stm == WHITE ? " w" : " b") + " - - 0 13", false, &st, nullptr);
                            if (pos.attackers_to(pos.square<KING>(~stm), stm))
                                continue;
                            const Value table = pos.is_immediate_game_end() ? VALUE_DRAW : pos.trapdoor_probe(0);
                            const MoveList<LEGAL> moves(pos);
                            Value best = moves.size() ? -VALUE_INFINITE
                                       : pos.checkers() ? mated_in(0) : VALUE_DRAW;
                            for (Move move : moves)
                            {
                                pos.do_move(move, next);
                                bool sameTurn = pos.side_to_move() == stm;
                                Value child = pos.is_immediate_game_end() ? VALUE_DRAW
                                              : pos.trapdoor_probe(sameTurn ? 0 : 1);
                                pos.undo_move(move);
                                best = std::max(best, sameTurn ? child : -child);
                            }
                            if (table != best)
                            {
                                std::cerr << pos.fen() << " expected " << best << " got " << table << '\n';
                                return 1;
                            }
                            ++checked;
                            if (table != VALUE_DRAW)
                            {
                                ++wins;
                                longest = std::max(longest, int(VALUE_MATE) - std::abs(table));
                            }
                        }
                    }
                }
    std::cout << checked << " positions, " << wins << " forced wins, longest mate "
              << longest << " plies\n";
    variants.clear_all();
    pieceMap.clear_all();
}
