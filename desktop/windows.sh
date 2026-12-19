#!/usr/bin/env bash
# Run in Git Bash with a native 64-bit Python, GNU Make and MinGW-w64.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export PYTHONUTF8=1
for arch in x86-64 x86-64-avx2; do
    build="$work/$arch"
    mkdir "$build"
    tar -cf - src/{Makefile,*.cpp,*.h,incbin,syzygy,nnue} | tar -xf - -C "$build"
    make -C "$build/src" -j4 ARCH="$arch" COMP=mingw build
    mkdir "$build/tests"
    cp tests/trapdoor_endgames.cpp "$build/tests/"
    make -C "$build/src" ARCH="$arch" COMP=mingw test-trapdoor-endgames
    "$build/src/test-trapdoor-endgames.exe"
    exe="$build/src/stockfish.exe"
    strip "$exe"
    "$exe" bench > "$build/bench.log" 2>&1
    tail -3 "$build/bench.log"
    grep -Eq 'Nodes searched *: 6180480' "$build/bench.log"
    ENGINE="$(cygpath -w "$exe")" python tests/trapdoor.py
    ENGINE="$(cygpath -w "$exe")" python desktop/test_units.py
done
python desktop/build.py "$work/x86-64/src/stockfish.exe" "$work/x86-64-avx2/src/stockfish.exe"
