#!/bin/bash
# Run with the universal2 Python build environment active.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export SOURCE_DATE_EPOCH=1797508800
for arch in apple-silicon x86-64-modern; do
    mkdir "$work/$arch"
    tar -cf - src/{Makefile,*.cpp,*.h,incbin,syzygy,nnue} | tar -xf - -C "$work/$arch"
    make -C "$work/$arch/src" -j8 ARCH="$arch" COMP=clang build
done
intel="$work/x86-64-modern/src/stockfish"
codesign --force --sign - --timestamp=none "$intel"
python3 desktop/build.py "$work/apple-silicon/src/stockfish" "$intel"
