#!/usr/bin/env bash
set -euo pipefail
cd /workspace/trapdoor
WORK=/workspace/nnue_run
NETS=$WORK/nets
ENG=./v10_nnue
BOOK=$WORK/book_balanced_1000.json

cp "$NETS/g1_before_256.bin" "$NETS/best_before.bin"
cp "$NETS/g1_six_256.bin" "$NETS/best_six.bin"

echo "[$(date +%H:%M:%S)] === GEN 2 DATAGEN START (60M @ 8000 nodes, 172 workers) ==="
nice -n 10 env PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/run_datagen.py \
  --engine "$ENG" --workers 172 --positions 60000000 --nodes 8000 --mode both --randplies 6 --seed 202 \
  --out "$WORK/g2_data" --overwrite \
  --before-net "$NETS/best_before.bin" --six-net "$NETS/best_six.bin"

PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/run_datagen.py --inspect "$WORK/g2_data" > /workspace/gen2_audit.txt
sed -n '1,15p' /workspace/gen2_audit.txt

echo "[$(date +%H:%M:%S)] === BUILD UHO BOOK [+50, +150] cp (600 openings) ==="
nice -n 10 env PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/make_balanced_book.py \
  --engine "$ENG" --workers 172 --target 600 --plies 8 --lo 50 --hi 150 --out "$WORK/book_uho_600.json"

echo "[$(date +%H:%M:%S)] === GEN 2 TRAIN L1=256 (Before + 8-bucket Six on G1+G2=110M) ==="
/venv/main/bin/python3 trapdoor/train_nnue.py \
  --data "$WORK/g2_data" "$WORK/g1_data" --target predrop --hidden 256 --epochs 30 \
  --batch-size 16384 --lr 1e-3 --wdl-weight 0.50 \
  --checkpoint "$NETS/g2_before_256.pt" --export-bin "$NETS/g2_before_256.bin"

/venv/main/bin/python3 trapdoor/train_nnue.py \
  --data "$WORK/g2_data" "$WORK/g1_data" --target postdrop --hidden 256 --six-buckets 8 --epochs 30 \
  --batch-size 16384 --lr 1e-3 --wdl-weight 0.50 \
  --checkpoint "$NETS/g2_six8_256.pt" --export-bin "$NETS/g2_six8_256.bin"

echo "[$(date +%H:%M:%S)] === GEN 2 SPRT vs GEN 1 (UHO book, TC=6+0.06) ==="
PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/fast_match.py \
  --cand "$ENG" --base "$ENG" \
  --cand-opt "BeforeNNUE=$NETS/g2_before_256.bin" --cand-opt "SixNNUE=$NETS/g2_six8_256.bin" \
  --base-opt "BeforeNNUE=$NETS/best_before.bin" --base-opt "SixNNUE=$NETS/best_six.bin" \
  --book "$WORK/book_uho_600.json" --pairs 200 --tc 6+0.06 --jobs 172 --sprt --elo0 0 --elo1 20 \
  --out "$WORK/match_g2_256_vs_g1.json"

echo "[$(date +%H:%M:%S)] === GEN 2 SPRT vs BASELINE (Balanced book, TC=6+0.06) ==="
PYTHONPATH=dependencies /venv/main/bin/python3 trapdoor/fast_match.py \
  --cand "$ENG" --base "$ENG" \
  --cand-opt "BeforeNNUE=$NETS/g2_before_256.bin" --cand-opt "SixNNUE=$NETS/g2_six8_256.bin" \
  --book "$BOOK" --pairs 200 --tc 6+0.06 --jobs 172 --sprt --elo0 0 --elo1 40 \
  --out "$WORK/match_g2_256_vs_base.json"

echo "[$(date +%H:%M:%S)] === GEN2_PIPELINE_DONE ==="
