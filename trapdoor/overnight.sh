#!/usr/bin/env bash
# Autonomous overnight NNUE training loop (Gen 1 -> Gen 2 -> Gen 3) for Trapdoor Chess.
# Designed for a 192-core / 48GB VRAM / 16GB disk Vast.ai box.
# Keeps disk usage under ~8 GB by cleaning up old .tdat shards after each generation.
set -euo pipefail

REPO="/workspace/trapdoor"
WORK="/workspace/nnue_run"
ENG="$REPO/v10_nnue"
BOOK="$WORK/book_balanced_1000.json"
NETS="$WORK/nets"
SUMMARY="/workspace/overnight_summary.txt"

mkdir -p "$WORK" "$NETS"
cd "$REPO"

CORES="$(PYTHONPATH=dependencies:trapdoor /venv/main/bin/python3 -c 'import serve; print(serve.CPUS)')"
WORKERS=$(( CORES > 8 ? CORES - 4 : CORES ))
MATCH_JOBS=$(( CORES > 16 ? CORES - 6 : CORES ))

log() {
    echo "[$(date '+%H:%M:%S')] $*" | tee -a "$SUMMARY"
}

log "=== OVERNIGHT NNUE RUN START | CORES=$CORES WORKERS=$WORKERS MATCH_JOBS=$MATCH_JOBS ==="

if [ ! -f "$BOOK" ]; then
    log "Building 1000-opening balanced book..."
    PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/make_balanced_book.py \
        --engine "$ENG" --workers "$WORKERS" --target 1000 --plies 8 --lo -80 --hi 80 \
        --out "$BOOK"
fi

# ---------------------------------------------------------------------------
# GEN 1: 50M positions (both pre+post drop) from baseline, compare L1=256 vs L1=512
# ---------------------------------------------------------------------------
if [ -d "$WORK/g1_data" ] && [ "$(ls -1 "$WORK/g1_data"/shard_*.tdat 2>/dev/null | wc -l)" -ge 100 ]; then
    log "--- GEN 1: Reusing existing g1_data shards ---"
else
    log "--- GEN 1: Datagen 50M positions (nodes=5000, mode=both) ---"
    rm -rf "$WORK/g1_data"
    PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/run_datagen.py \
        --engine "$ENG" --workers "$WORKERS" --positions 50000000 --nodes 5000 \
        --mode both --randplies 6 --seed 101 --out "$WORK/g1_data" --overwrite
fi

(PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/run_datagen.py --inspect "$WORK/g1_data" || true) | sed -n '1,16p' | tee -a "$SUMMARY"

for L1 in 256 512; do
    log "--- GEN 1: Training BeforeNet & SixNet (L1=$L1) ---"
    /venv/main/bin/python3 trapdoor/train_nnue.py \
        --data "$WORK/g1_data" --target predrop --hidden "$L1" --epochs 30 \
        --batch-size 16384 --lr 1e-3 --wdl-weight 0.55 \
        --checkpoint "$NETS/g1_before_${L1}.pt" --export-bin "$NETS/g1_before_${L1}.bin"

    /venv/main/bin/python3 trapdoor/train_nnue.py \
        --data "$WORK/g1_data" --target postdrop --hidden "$L1" --six-buckets 4 --epochs 30 \
        --batch-size 16384 --lr 1e-3 --wdl-weight 0.55 \
        --checkpoint "$NETS/g1_six_${L1}.pt" --export-bin "$NETS/g1_six_${L1}.bin"

    log "--- GEN 1: Timed SPRT L1=$L1 (Before+Six) vs Baseline (TC=6+0.06) ---"
    PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/fast_match.py \
        --cand "$ENG" --base "$ENG" \
        --cand-opt "BeforeNNUE=$NETS/g1_before_${L1}.bin" \
        --cand-opt "SixNNUE=$NETS/g1_six_${L1}.bin" \
        --book "$BOOK" --pairs 200 --tc 6+0.06 --jobs "$MATCH_JOBS" --sprt --elo0 0 --elo1 25 \
        --out "$WORK/match_g1_${L1}_vs_base.json" | tail -n 30 | tee -a "$SUMMARY"
done

# Pick best L1 from Gen 1 by Elo
BEST_L1="$(/venv/main/bin/python3 -c "
import json
e256 = json.load(open('$WORK/match_g1_256_vs_base.json'))['summary']['stats'].get('elo', -999)
e512 = json.load(open('$WORK/match_g1_512_vs_base.json'))['summary']['stats'].get('elo', -999)
print(512 if e512 >= e256 else 256)
")"
cp "$NETS/g1_before_${BEST_L1}.bin" "$NETS/best_before.bin"
cp "$NETS/g1_six_${BEST_L1}.bin" "$NETS/best_six.bin"
log "=== GEN 1 WINNER: L1=$BEST_L1 ==="

# ---------------------------------------------------------------------------
# GEN 2: 60M positions using Gen 1 winner (nodes=8000, mode=both), train on G1+G2
# ---------------------------------------------------------------------------
log "--- GEN 2: Datagen 60M positions (nodes=8000, L1=$BEST_L1) ---"
rm -rf "$WORK/g2_data"
PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/run_datagen.py \
    --engine "$ENG" --workers "$WORKERS" --positions 60000000 --nodes 8000 \
    --mode both --randplies 6 --seed 202 --out "$WORK/g2_data" --overwrite \
    --before-net "$NETS/best_before.bin" --six-net "$NETS/best_six.bin"

(PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/run_datagen.py --inspect "$WORK/g2_data" || true) | sed -n '1,16p' | tee -a "$SUMMARY"

log "--- GEN 2: Training BeforeNet & SixNet (L1=$BEST_L1 on G1+G2) ---"
/venv/main/bin/python3 trapdoor/train_nnue.py \
    --data "$WORK/g2_data" "$WORK/g1_data" --target predrop --hidden "$BEST_L1" --epochs 30 \
    --batch-size 16384 --lr 1e-3 --wdl-weight 0.50 \
    --checkpoint "$NETS/g2_before.pt" --export-bin "$NETS/g2_before.bin"

/venv/main/bin/python3 trapdoor/train_nnue.py \
    --data "$WORK/g2_data" "$WORK/g1_data" --target postdrop --hidden "$BEST_L1" --six-buckets 4 --epochs 30 \
    --batch-size 16384 --lr 1e-3 --wdl-weight 0.50 \
    --checkpoint "$NETS/g2_six.pt" --export-bin "$NETS/g2_six.bin"

log "--- GEN 2: Timed SPRT vs Gen 1 (TC=6+0.06) ---"
PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/fast_match.py \
    --cand "$ENG" --base "$ENG" \
    --cand-opt "BeforeNNUE=$NETS/g2_before.bin" --cand-opt "SixNNUE=$NETS/g2_six.bin" \
    --base-opt "BeforeNNUE=$NETS/best_before.bin" --base-opt "SixNNUE=$NETS/best_six.bin" \
    --book "$BOOK" --pairs 200 --tc 6+0.06 --jobs "$MATCH_JOBS" --sprt --elo0 0 --elo1 20 \
    --out "$WORK/match_g2_vs_g1.json" | tail -n 30 | tee -a "$SUMMARY"

G2_ELO="$(/venv/main/bin/python3 -c "import json; print(json.load(open('$WORK/match_g2_vs_g1.json'))['summary']['stats'].get('elo', -999))")"
if /venv/main/bin/python3 -c "import sys; sys.exit(0 if float('$G2_ELO') > 0 else 1)"; then
    cp "$NETS/g2_before.bin" "$NETS/best_before.bin"
    cp "$NETS/g2_six.bin" "$NETS/best_six.bin"
    log "=== GEN 2 ACCEPTED (+$G2_ELO Elo vs Gen 1) ==="
else
    log "=== GEN 2 REJECTED ($G2_ELO Elo vs Gen 1); keeping Gen 1 ==="
fi

# Free Gen 1 shards to stay well under 16 GB disk cap
rm -rf "$WORK/g1_data"

# ---------------------------------------------------------------------------
# GEN 3: 80M positions using best net (nodes=12000, mode=both), train on G2+G3
# ---------------------------------------------------------------------------
log "--- GEN 3: Datagen 80M positions (nodes=12000, L1=$BEST_L1) ---"
rm -rf "$WORK/g3_data"
PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/run_datagen.py \
    --engine "$ENG" --workers "$WORKERS" --positions 80000000 --nodes 12000 \
    --mode both --randplies 6 --seed 303 --out "$WORK/g3_data" --overwrite \
    --before-net "$NETS/best_before.bin" --six-net "$NETS/best_six.bin"

(PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/run_datagen.py --inspect "$WORK/g3_data" || true) | sed -n '1,16p' | tee -a "$SUMMARY"

log "--- GEN 3: Training BeforeNet & SixNet (L1=$BEST_L1 on G2+G3) ---"
/venv/main/bin/python3 trapdoor/train_nnue.py \
    --data "$WORK/g3_data" "$WORK/g2_data" --target predrop --hidden "$BEST_L1" --epochs 30 \
    --batch-size 16384 --lr 1e-3 --wdl-weight 0.50 \
    --checkpoint "$NETS/g3_before.pt" --export-bin "$NETS/g3_before.bin"

/venv/main/bin/python3 trapdoor/train_nnue.py \
    --data "$WORK/g3_data" "$WORK/g2_data" --target postdrop --hidden "$BEST_L1" --six-buckets 4 --epochs 30 \
    --batch-size 16384 --lr 1e-3 --wdl-weight 0.50 \
    --checkpoint "$NETS/g3_six.pt" --export-bin "$NETS/g3_six.bin"

log "--- GEN 3: Timed SPRT vs Best (TC=8+0.08) ---"
PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/fast_match.py \
    --cand "$ENG" --base "$ENG" \
    --cand-opt "BeforeNNUE=$NETS/g3_before.bin" --cand-opt "SixNNUE=$NETS/g3_six.bin" \
    --base-opt "BeforeNNUE=$NETS/best_before.bin" --base-opt "SixNNUE=$NETS/best_six.bin" \
    --book "$BOOK" --pairs 200 --tc 8+0.08 --jobs "$MATCH_JOBS" --sprt --elo0 0 --elo1 20 \
    --out "$WORK/match_g3_vs_best.json" | tail -n 30 | tee -a "$SUMMARY"

G3_ELO="$(/venv/main/bin/python3 -c "import json; print(json.load(open('$WORK/match_g3_vs_best.json'))['summary']['stats'].get('elo', -999))")"
if /venv/main/bin/python3 -c "import sys; sys.exit(0 if float('$G3_ELO') > 0 else 1)"; then
    cp "$NETS/g3_before.bin" "$NETS/best_before.bin"
    cp "$NETS/g3_six.bin" "$NETS/best_six.bin"
    log "=== GEN 3 ACCEPTED (+$G3_ELO Elo vs previous best) ==="
else
    log "=== GEN 3 REJECTED ($G3_ELO Elo vs previous best) ==="
fi

# Final confirmation match: Best NNUE vs Baseline (400 games at 10+0.1)
log "--- FINAL CONFIRMATION: Best NNUE vs Baseline (400 games, TC=10+0.1) ---"
PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/fast_match.py \
    --cand "$ENG" --base "$ENG" \
    --cand-opt "BeforeNNUE=$NETS/best_before.bin" --cand-opt "SixNNUE=$NETS/best_six.bin" \
    --book "$BOOK" --pairs 200 --tc 10+0.1 --jobs "$MATCH_JOBS" \
    --out "$WORK/match_final_vs_base.json" | tail -n 30 | tee -a "$SUMMARY"

log "=== OVERNIGHT RUN COMPLETE | Best nets: $NETS/best_before.bin & $NETS/best_six.bin ==="
