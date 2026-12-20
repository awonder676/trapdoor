#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
OUT="${1:-./trapdoor_datagen}"
OBJDIR="build_linux_obj"
rm -rf "$OBJDIR"
mkdir -p "$OBJDIR"

SRCS=(
    benchmark.cpp bitbase.cpp bitboard.cpp endgame.cpp evaluate.cpp main.cpp
    material.cpp misc.cpp movegen.cpp movepick.cpp pawns.cpp position.cpp psqt.cpp
    search.cpp thread.cpp timeman.cpp trapdoor_datagen.cpp tt.cpp uci.cpp ucioption.cpp tune.cpp
    syzygy/tbprobe.cpp partner.cpp parser.cpp piece.cpp variant.cpp xboard.cpp
)

CXXFLAGS=(
    -std=c++17 -O3 -march=native -DNDEBUG
    -DIS_64BIT -DUSE_POPCNT -DUSE_PREFETCH
    -DNNUE_EMBEDDING_OFF -DTDC_TIMEMAN -DTDC_PREDROP_NMP -DTDC_FAST_CONSTEXPR -flto=auto
    -fno-exceptions -Wall -Wextra -Wcast-qual -Isrc
)

JOBS="$(nproc 2>/dev/null || echo 4)"
echo "Building $OUT with g++ ($JOBS jobs)..."

OBJS=()
pids=()
for rel in "${SRCS[@]}"; do
    obj="$OBJDIR/${rel//\//_}.o"
    OBJS+=("$obj")
    g++ "${CXXFLAGS[@]}" -c "src/$rel" -o "$obj" &
    pids+=($!)
    if [ "${#pids[@]}" -ge "$JOBS" ]; then
        wait "${pids[0]}"
        pids=("${pids[@]:1}")
    fi
done
for pid in "${pids[@]}"; do
    wait "$pid"
done

g++ -O3 -march=native -flto=auto "${OBJS[@]}" -pthread -o "$OUT"
rm -rf "$OBJDIR"
echo "Built $OUT ($(du -h "$OUT" | cut -f1))"
