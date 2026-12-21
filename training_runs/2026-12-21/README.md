# Training run, 2026-12-21 (Gen 1 and Gen 2)

- `nets/`: exported nets (`.bin`, for the engine) and PyTorch checkpoints (`.pt`, to resume or fine-tune)
- `run_gen2.sh`: the exact Gen 2 pipeline. Gen 1 used `trapdoor/overnight.sh`.
- `book_*.json`: opening books used in the matches
- `match_*.json`: full match reports. Gen 2 vs Gen 1: +1.7 +/- 15.6 Elo over 400 games (about level).
- `*.log`, `gen2_audit.txt`: raw logs and the data audit
- `data.sha256`: checksums of the training shards

The training data itself is not in git: `g1_data` (50M positions, 1.6 GB, 5,000 nodes) and
`g2_data` (60M positions, 1.92 GB, 8,000 nodes, seed 202, generated with the Gen 1 L1=256 nets).
