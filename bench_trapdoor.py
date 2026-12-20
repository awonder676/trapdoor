"""Fixed-depth Trapdoor NPS & exact node-count benchmark."""
import json
import re
import subprocess
import sys
from pathlib import Path
from time import perf_counter

POSITIONS = [
    ("pre_startpos_d13", "position startpos", 13),
    ("pre_mid_p14_d12",
     "position startpos moves d2d4 d7d5 c2c4 e7e6 b1c3 g8f6 g1f3 f8e7 c1f4 c7c6 e2e3 b8d7 d1c2 f6h5",
     12),
    ("post_6x6_mg_d14",
     "position fen 8/1k2r3/2p2p2/3n4/2P2N2/1B3P2/2K2R2/8 w - - 0 13",
     14),
    ("post_6x6_eg_d16",
     "position fen 8/1k6/2p2p2/3n4/2P2P2/1B6/2K5/8 w - - 0 18",
     16),
]

INFO_RE = re.compile(r"\bnodes (\d+)\b.*\bnps (\d+)\b.*\btime (\d+)\b")


def bench_one(binary, pos_cmd, depth, hash_mb=32):
    proc = subprocess.Popen(
        [str(binary)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
    )

    def send(cmd):
        proc.stdin.write(cmd + "\n")
        proc.stdin.flush()

    def wait_prefix(prefix):
        lines = []
        for line in proc.stdout:
            line = line.strip()
            lines.append(line)
            if line.startswith(prefix):
                return lines
        raise RuntimeError(f"Engine exited early waiting for {prefix}")

    send("uci")
    wait_prefix("uciok")
    send("setoption name UCI_Variant value trapdoor")
    send("setoption name Threads value 1")
    send(f"setoption name Hash value {hash_mb}")
    send("ucinewgame")
    send("isready")
    wait_prefix("readyok")
    send(pos_cmd)
    t0 = perf_counter()
    send(f"go depth {depth}")
    lines = wait_prefix("bestmove ")
    wall_ms = (perf_counter() - t0) * 1000
    send("quit")
    proc.wait(timeout=5)

    nodes = nps = elapsed = 0
    bestmove = lines[-1].split()[1]
    for line in lines:
        if line.startswith("info depth ") and "nodes " in line:
            m = INFO_RE.search(line)
            if m:
                nodes, nps, elapsed = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return dict(nodes=nodes, nps=nps, time_ms=elapsed, wall_ms=round(wall_ms), bestmove=bestmove)


def main():
    binary = Path(sys.argv[1])
    reps = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    results = {}
    total_nodes = 0
    total_ms = 0
    print(f"=== Benchmark: {binary.name} (reps={reps}) ===")
    for name, pos_cmd, depth in POSITIONS:
        runs = [bench_one(binary, pos_cmd, depth) for _ in range(reps)]
        best = max(runs, key=lambda r: r["nps"])
        results[name] = best
        total_nodes += best["nodes"]
        total_ms += best["time_ms"]
        print(f"  {name:20s}  nodes={best['nodes']:8d}  nps={best['nps']:9d}  time={best['time_ms']:5d}ms  best={best['bestmove']}")
    avg_nps = int(total_nodes * 1000 / max(total_ms, 1))
    print(f"  {'TOTAL':20s}  nodes={total_nodes:8d}  nps={avg_nps:9d}  time={total_ms:5d}ms")
    if len(sys.argv) > 3:
        Path(sys.argv[3]).write_text(json.dumps(dict(binary=binary.name, results=results, total_nodes=total_nodes, total_ms=total_ms, avg_nps=avg_nps), indent=2) + "\n")


if __name__ == "__main__":
    main()
