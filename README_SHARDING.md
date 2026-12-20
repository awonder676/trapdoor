# Trapdoor Chess — Multi-PC Sharded Round-Robin Guide

This repository contains the optimized Trapdoor Chess engine source, **6 statically-linked Round-Robin binaries** (in `rr_bins/`), the **20-line curated Trapdoor opening book** (`trapdoor/trapdoor_book_20.json`), and sharded tournament runners (`trapdoor/round_robin.py` and `trapdoor/fast_match.py`).

Because every binary in `rr_bins/` is linked with `-static`, the **second (faster) PC only needs Git and Python 3** — no C++ compiler required!

---

## Round-Robin Engines (`rr_bins/`)

| Binary | Description |
| :--- | :--- |
| `v0_stage1c.exe` | **Base:** Batch 1 winner (Slim `StateInfo`, stripped fairy variants, `PIECE_TYPE_BITS=3`, incremental AVX2 accumulators & SIMD SCReLU). Bit-exact `554,536` bench nodes. |
| `v1_corr_post.exe` | `v0` + **Post-drop-only** Pawn+Material Correction History (`TDC_CORR_POST`) |
| `v2_razor_iir.exe` | `v0` + Shallow Razoring + Cut-node IIR (`TDC_RAZOR_IIR`, keeps original PV IIR) |
| `v3_neg_ext.exe` | `v0` + Negative Singular Extensions (`TDC_NEG_EXT`, keeps Multi-Cut) |
| `v4_cap_lmr.exe` | `v0` + Capture History LMR + shallower LMR re-search only (`TDC_CAP_LMR`, no `doDeeperSearch` blowup) |
| `v5_fast_lto.exe` | `v0` + compile-time constant dead variant getters + `-flto -march=native` (`TDC_FAST_CONSTEXPR`) |
| `stage0_baseline.exe` | Original untouched B95 1.2.0 binary (for head-to-head validation) |

There are $\binom{6}{2} = 15$ pairings × 40 games/pairing (20 openings × 2 colors) = **600 games total (200 games/engine)**.

---

## 1. On the **Fast PC** (run pairings `1-10/15`, ~2/3 of the tournament)

```powershell
git clone <YOUR_GITHUB_REPO_URL>
cd <repo-folder>
mkdir results -Force

# Set PYTHONPATH to the vendored python-chess dependency
$env:PYTHONPATH="$PWD\dependencies"

# Run shard 1-10/15 (adjust --jobs to ~75% of your fast PC's logical cores, e.g. 12 or 16)
python trapdoor\round_robin.py `
  --engines rr_bins\v0_stage1c.exe rr_bins\v1_corr_post.exe rr_bins\v2_razor_iir.exe rr_bins\v3_neg_ext.exe rr_bins\v4_cap_lmr.exe rr_bins\v5_fast_lto.exe `
  --book trapdoor\trapdoor_book_20.json `
  --tc 5+0.05 `
  --hash 64 `
  --jobs 12 `
  --shard 1-10/15 `
  --out results\shard_fastpc.json

# Push shard results back to GitHub
git add results\shard_fastpc.json
git commit -m "Add fast PC round-robin shard 1-10/15"
git push
```

> **Note:** Checkpoints are written after every single pairing, so if interrupted you won't lose completed pairings.

---

## 2. On the **Laptop** (run pairings `11-15/15`, ~1/3 of the tournament)

```powershell
$env:PYTHONPATH="$PWD\dependencies"

python trapdoor\round_robin.py `
  --engines rr_bins\v0_stage1c.exe rr_bins\v1_corr_post.exe rr_bins\v2_razor_iir.exe rr_bins\v3_neg_ext.exe rr_bins\v4_cap_lmr.exe rr_bins\v5_fast_lto.exe `
  --book trapdoor\trapdoor_book_20.json `
  --tc 5+0.05 `
  --hash 64 `
  --jobs 8 `
  --shard 11-15/15 `
  --out results\shard_laptop.json
```

---

## 3. Merge Both Shards into Full 6×6 Cross-Table & Leaderboard

Once the fast PC pushes `results\shard_fastpc.json`:

```powershell
git pull
python trapdoor\round_robin.py `
  --merge results\shard_fastpc.json results\shard_laptop.json `
  --out results\rr_merged_600g.json
```

*(Note: `v5_fast_lto.exe` uses `-march=native` compiled on the laptop's AVX2 CPU; if the fast PC is an older non-AVX2 CPU, rebuild `v5` locally, though any modern Intel/AMD desktop supports AVX2.)*
