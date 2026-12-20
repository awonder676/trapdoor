# Trapdoor Chess — Multi-PC Sharded Testing & PGN Guide

This repository contains the optimized Trapdoor Chess engine source, statically-linked binaries (in `rr_bins/`), the curated Trapdoor opening book (`trapdoor/trapdoor_book_20.json`), sharded tournament/match runners (`trapdoor/fast_match.py` and `trapdoor/round_robin.py`), and the automated PGN/anomaly checker (`trapdoor/check_pgn.py`).

Because every binary in `rr_bins/` is linked with `-static`, the **second (faster) PC only needs Git and Python 3** — no C++ compiler required!

---

## Binaries (`rr_bins/`)

| Binary | Description |
| :--- | :--- |
| `stage0_baseline.exe` | Original untouched B95 1.2.0 binary |
| `v0_stage1c.exe` | **Current base:** Batch 1 winner (Slim `StateInfo`, stripped fairy variants, `PIECE_TYPE_BITS=3`, incremental AVX2 accumulators & SIMD SCReLU). Bit-exact `554,536` bench nodes. |
| `v1_corr_post.exe` | `v0` + post-drop-only Pawn+Material Correction History (`TDC_CORR_POST`) |
| `v2_razor_iir.exe` | `v0` + Shallow Razoring + Cut-node IIR (`TDC_RAZOR_IIR`) |
| `v3_neg_ext.exe` | `v0` + Negative Singular Extensions (`TDC_NEG_EXT`) |
| `v4_cap_lmr.exe` | `v0` + Capture History LMR + shallower re-search (`TDC_CAP_LMR`) |
| `v5_fast_lto.exe` | `v0` + compile-time constant dead variant getters + `-flto -march=native` (`TDC_FAST_CONSTEXPR`) |
| `v6_sac_search.exe` | **`v0` + Move 8–12 Trapdoor Sacrifice Search** (`TDC_SAC_SEARCH`: rim desperado SEE exemption, expanded king-trap protection for interior checks & exit-square blocks, post-drop promo-push protection, drop-crossing LMR floor) |

---

## Current Test: `v6_sac_search` vs `v0_stage1c` (256 games @ `10+0.1`, `dev` suite)

`fast_match.py` uses a **flat game queue** (keeping all workers busy without per-pair barriers), checkpoints after every completed pair, records per-move `depth`/`score`/`ms`/`rem_ms` telemetry, and exports annotated PGN files (`--pgn`).

### 1. On the **Fast PC** (pairs `1-88/128` = 176 games)

```powershell
git pull
$env:PYTHONPATH="$PWD\dependencies"

# Adjust --jobs to ~75% of logical CPUs on that PC (e.g. 12 or 16)
python trapdoor\fast_match.py `
  --cand rr_bins\v6_sac_search.exe `
  --base rr_bins\v0_stage1c.exe `
  --tc 10+0.1 `
  --suite dev `
  --pairs 128 `
  --shard 1-88/128 `
  --hash 64 `
  --jobs 12 `
  --out results\v6_vs_v0_10s_fastpc.json `
  --pgn results\v6_vs_v0_10s_fastpc.pgn

git add results\v6_vs_v0_10s_fastpc.json results\v6_vs_v0_10s_fastpc.pgn
git commit -m "Add fast PC v6 vs v0 10+0.1 shard 1-88/128"
git push
```

### 2. On the **Laptop** (pairs `89-128/128` = 80 games)

```powershell
$env:PYTHONPATH="$PWD\dependencies"

python trapdoor\fast_match.py `
  --cand rr_bins\v6_sac_search.exe `
  --base rr_bins\v0_stage1c.exe `
  --tc 10+0.1 `
  --suite dev `
  --pairs 128 `
  --shard 89-128/128 `
  --hash 64 `
  --jobs 8 `
  --out results\v6_vs_v0_10s_laptop.json `
  --pgn results\v6_vs_v0_10s_laptop.pgn
```

### 3. Merge Shards, Export PGN & Run Anomaly Audit

```powershell
git pull
python trapdoor\fast_match.py `
  --merge results\v6_vs_v0_10s_fastpc.json results\v6_vs_v0_10s_laptop.json `
  --out results\v6_vs_v0_10s_merged.json `
  --pgn results\v6_vs_v0_10s_merged.pgn

python trapdoor\check_pgn.py results\v6_vs_v0_10s_merged.json
```

---

## Previous Test Archive: 6-Engine Round-Robin (600 games @ `5+0.05`)

Merged results saved in `results/rr_merged_600g.json` (0 timeouts across all 15 pairings).
