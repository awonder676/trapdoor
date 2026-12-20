/*
  Fairy-Stockfish, a UCI chess variant playing engine derived from Stockfish
  Copyright (C) 2018-2022 Fabian Fichter
*/

#include <string>
#include <iostream>
#include <fstream>
#include <sstream>

#include "parser.h"
#include "piece.h"
#include "variant.h"

using std::string;

namespace Stockfish {

VariantMap variants;  // Global object

namespace {
Variant* variant_base() {
    Variant* v = new Variant();
    return v;
}
Variant* chess_variant_base() {
    Variant* v          = variant_base()->init();
    v->pieceToCharTable = "PNBRQ.Kpnbrq.k";
    return v;
}
Variant* chess_variant() {
    Variant* v   = chess_variant_base()->init();
    v->nnueAlias = "nn-";
    return v;
}
// The outer ring falls after Black's twelfth move.
Variant* trapdoor_variant() {
    Variant* v      = chess_variant_base()->init();
    v->trapdoor     = true;
    v->fastTrapdoor = true;
    v->endgameEval  = NO_EG_EVAL;
    return v;
}
Variant* chess960_variant() {
    Variant* v   = chess_variant()->init();
    v->chess960  = true;
    v->nnueAlias = "nn-";
    return v;
}
}  // namespace

void VariantMap::init() {
    add("chess", chess_variant());
    add("trapdoor", trapdoor_variant());
    add("normal", chess_variant());
    add("fischerandom", chess960_variant());
}

Variant* Variant::conclude() {
    if (!doubleStep)
        doubleStepRegion[WHITE] = doubleStepRegion[BLACK] = 0;
    if (!doubleStepRegion[WHITE] && !doubleStepRegion[BLACK])
        doubleStep = false;

    boardBB = 0;
    for (File f = FILE_A; f <= maxFile && f < FILE_NB; ++f)
        boardBB |= file_bb(f);
    Bitboard ranks = 0;
    for (Rank r = RANK_1; r <= maxRank && r < RANK_NB; ++r)
        ranks |= rank_bb(r);
    boardBB &= ranks;

    fastAttacks        = (pieceTypes & ~CHESS_PIECES) == 0 && kingType == KING;
    fastAttacks2       = fastAttacks;
    fastAttacksXiangqi = false;
    fastAttacksJanggi  = false;
    fastLegal          = kingType == KING && !blastOnCapture && wallingRule == NO_WALLING;

    nnueKing       = NO_PIECE_TYPE;
    nnueUsePockets = false;
    nnueDimensions = 0;
    nnueMaxPieces  = 0;

    endgameEval =
      endgameEval != EG_EVAL_CHESS
          || (endgameEval == EG_EVAL_CHESS && extinctionValue == VALUE_NONE
              && checkmateValue == -VALUE_MATE && stalemateValue == VALUE_DRAW && !materialCounting
              && !(flagRegion[WHITE] || flagRegion[BLACK]) && !mustCapture && !checkCounting
              && !makpongRule && !connectN && !blastOnCapture && !petrifyOnCaptureTypes
              && !capturesToHand && !twoBoards && kingType == KING)
        ? endgameEval
        : NO_EG_EVAL;

    shogiStylePromotions = false;
    connectDirections.clear();
    connectPieceTypesTrimmed = NO_PIECE_SET;
    return this;
}

template<bool DoCheck>
void VariantMap::parse_istream(std::istream&) {}

template void VariantMap::parse_istream<true>(std::istream&);
template void VariantMap::parse_istream<false>(std::istream&);

template<bool DoCheck>
void VariantMap::parse(std::string) {}

template void VariantMap::parse<true>(std::string path);
template void VariantMap::parse<false>(std::string path);

void VariantMap::add(std::string s, Variant* v) {
    insert(std::pair<std::string, const Variant*>(s, v->conclude()));
}

void VariantMap::clear_all() {
    for (auto const& element : *this)
        delete element.second;
    clear();
}

std::vector<std::string> VariantMap::get_keys() {
    std::vector<std::string> keys;
    for (auto const& element : *this)
        keys.push_back(element.first);
    return keys;
}

}  // namespace Stockfish
