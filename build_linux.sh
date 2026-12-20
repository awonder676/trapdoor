#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
OUT="./trapdoor_datagen"
USE_PGO=1
for arg in "$@"; do
    if [ "$arg" = "--no-pgo" ]; then
        USE_PGO=0
    else
        OUT="$arg"
    fi
done

OBJDIR="build_linux_obj"
PGODIR="$PWD/build_linux_pgo"
PGO_TMP="$PWD/build_linux_pgo.tdat"

SRCS=(
    benchmark.cpp bitbase.cpp bitboard.cpp endgame.cpp evaluate.cpp main.cpp
    material.cpp misc.cpp movegen.cpp movepick.cpp pawns.cpp position.cpp psqt.cpp
    search.cpp thread.cpp timeman.cpp trapdoor_datagen.cpp trapdoor_nnue.cpp tt.cpp uci.cpp ucioption.cpp tune.cpp
    syzygy/tbprobe.cpp partner.cpp parser.cpp piece.cpp variant.cpp xboard.cpp
)

BASE_CXXFLAGS=(
    -std=c++17 -O3 -march=native -DNDEBUG
    -DIS_64BIT -DUSE_POPCNT -DUSE_PREFETCH
    -DNNUE_EMBEDDING_OFF -DTDC_TIMEMAN -DTDC_PREDROP_NMP -DTDC_FAST_CONSTEXPR
    -fno-exceptions -Wall -Wextra -Wcast-qual -Isrc
)

JOBS="$(nproc 2>/dev/null || echo 4)"

compile_all() {
    local extra_flags=("$@")
    rm -rf "$OBJDIR"
    mkdir -p "$OBJDIR"
    OBJS=()
    local pids=()
    for rel in "${SRCS[@]}"; do
        local obj="$OBJDIR/${rel//\//_}.o"
        OBJS+=("$obj")
        g++ "${BASE_CXXFLAGS[@]}" "${extra_flags[@]}" -c "src/$rel" -o "$obj" &
        pids+=($!)
        if [ "${#pids[@]}" -ge "$JOBS" ]; then
            wait "${pids[0]}"
            pids=("${pids[@]:1}")
        fi
    done
    for pid in "${pids[@]}"; do
        wait "$pid"
    done
}

if [ "$USE_PGO" -eq 1 ]; then
    echo "=== Pass 1/2: PGO profile-generate ($JOBS jobs) ==="
    rm -rf "$PGODIR" "$PGO_TMP"
    mkdir -p "$PGODIR"
    compile_all "-fprofile-generate=$PGODIR"
    g++ -O3 -march=native "-fprofile-generate=$PGODIR" "${OBJS[@]}" -pthread -o "$OUT"

    echo "=== Profiling Trapdoor early datagen workload ==="
    "$OUT" datagen out "$PGO_TMP" positions 2500 nodes 3000 hash 1 seed 7 mode early
    rm -f "$PGO_TMP"

    echo "=== Pass 2/2: PGO profile-use + LTO ($JOBS jobs) ==="
    compile_all "-fprofile-use=$PGODIR" -fprofile-correction -flto=auto
    g++ -O3 -march=native "-fprofile-use=$PGODIR" -fprofile-correction -flto=auto "${OBJS[@]}" -pthread -o "$OUT"
    rm -rf "$OBJDIR" "$PGODIR"
else
    echo "Building $OUT with LTO (no PGO, $JOBS jobs)..."
    compile_all -flto=auto
    g++ -O3 -march=native -flto=auto "${OBJS[@]}" -pthread -o "$OUT"
    rm -rf "$OBJDIR"
fi

echo "Built $OUT ($(du -h "$OUT" | cut -f1))"
