#!/usr/bin/env bash
# Start the Trapdoor v1 board. Usage: bash run.sh [gen1|gen2] [extra serve.py options]
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
GEN=gen2
case "${1:-}" in gen1|gen2) GEN="$1"; shift ;; esac
ENG=./engine/trapdoor_v1_linux
chmod +x "$ENG"
# The engine is compiled for the CPU it was built on; rebuild if this one can't run it.
if ! printf 'uci\nquit\n' | "$ENG" 2>/dev/null | grep -q uciok; then
    echo "Engine can't run on this CPU; rebuilding from src (needs g++)..."
    bash build_linux.sh ./engine/trapdoor_v1_linux
fi
export PYTHONPATH="$PWD/dependencies:$PWD/trapdoor" PYTHONDONTWRITEBYTECODE=1
# Leave two cores free for the web server and SSH.
THREADS="$(python3 -c 'import serve; print(max(1, serve.CPUS - 2))')"
exec python3 trapdoor/serve.py --engine "$ENG" \
    --before-net "nets/$GEN/before.bin" --six-net "nets/$GEN/six.bin" \
    --threads "$THREADS" --hash 4096 --studies-dir studies "$@"
