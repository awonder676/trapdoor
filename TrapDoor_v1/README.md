# TrapDoor v1 (2026-12-21)

Self-contained Trapdoor Chess board, engine and nets. Source: github.com/awonder676/trapdoor, master `da398f9`.

## Run
- This PC: `run.bat` (4 threads by default; change it on the page)
- Linux box: `bash run.sh`, then open http://127.0.0.1:8765 through an SSH tunnel
- Add `gen1` to either one to use the Gen 1 nets. Default is `gen2`.

## Contents
- `engine/trapdoor_v1_linux`: Linux engine, the exact `v10_nnue` binary used in the matches
  (sha256 44af440b...). Built for its box's CPU; run.sh rebuilds it from `src/` if the CPU can't run it.
- `engine/trapdoor_v1.exe`: Windows build of the same source. Gave identical fixed-depth
  results to the Linux engine on 7 test positions (before and after the drop).
- `nets/gen1`: L1=256, 4-bucket SixNet, trained on 50M positions (the nets on master)
- `nets/gen2`: L1=256, 8-bucket SixNet, trained on 110M positions
- `results/`: full match reports

## Results (6s + 0.06s per move)
| Match | Games | W/D/L | Elo |
|---|---|---|---|
| Gen 2 vs Gen 1 | 400 | 85/232/83 | +1.7 +/- 15.6 (about level) |
| Gen 2 vs classical | 318 | 87/204/28 | +65.2 +/- 21.9 |
| Gen 1 vs classical | 264 | 66/173/25 | +54.4 +/- 22.5 |

Studies are saved in `studies/` inside this folder, on whichever machine runs the board.
