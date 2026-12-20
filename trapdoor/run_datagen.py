"""Cross-platform multi-worker launcher and binary shard inspector for Trapdoor C++ datagen.

Examples:
  # Generate 10M quiet positions across 12 workers (Windows):
  python trapdoor/run_datagen.py --engine rr_bins/v9_datagen.exe --workers 12 --positions 10000000 --nodes 5000 --mode both --out shards

  # Generate 80M quiet pre-drop positions on a 56-vCPU GCP Spot VM (Linux):
  python3 trapdoor/run_datagen.py --engine ./trapdoor_datagen --workers 56 --positions 80000000 --nodes 5000 --mode predrop --out ~/shards

  # Inspect generated .tdat shard(s) and print decoded ASCII sample boards:
  python trapdoor/run_datagen.py --inspect shards
"""
import argparse
from collections import Counter
from pathlib import Path
import random
import re
import signal
import statistics
import struct
import subprocess
import sys
import threading
import time

RECORD_FMT = "<Q16shBBBBBB"
RECORD_SIZE = struct.calcsize(RECORD_FMT)
assert RECORD_SIZE == 32

PIECE_CHARS = "PNBRQKpnbrqk"
KV_RE = re.compile(r"(\w+)=(\S+)")


def default_engine():
    root = Path(__file__).resolve().parents[1]
    if sys.platform == "win32":
        return root / "rr_bins" / "v9_datagen.exe"
    return root / "trapdoor_datagen"


def decode_sample(raw):
    occ, pcs, score, stm, left, wdl, phase, wk_sq, bk_sq = struct.unpack(RECORD_FMT, raw)
    board = ["."] * 64
    b = occ
    idx = 0
    while b and idx < 32:
        lsb = b & -b
        sq = lsb.bit_length() - 1
        b ^= lsb
        byte = pcs[idx >> 1]
        nib = (byte & 0xF) if (idx & 1) == 0 else ((byte >> 4) & 0xF)
        board[sq] = PIECE_CHARS[nib] if nib < 12 else "?"
        idx += 1
    return {
        "board": board,
        "occ": occ,
        "score": score,
        "stm": stm,
        "left": left,
        "wdl": wdl,
        "phase": phase,
        "wk_sq": wk_sq,
        "bk_sq": bk_sq,
    }


def render_ascii(sample):
    lines = []
    for r in range(7, -1, -1):
        row = []
        for f in range(8):
            ch = sample["board"][r * 8 + f]
            if sample["left"] == 0 and (r in (0, 7) or f in (0, 7)) and ch == ".":
                ch = "*"
            row.append(ch)
        lines.append(f"  {r + 1} " + " ".join(row))
    lines.append("    a b c d e f g h")
    return "\n".join(lines)


def inspect_shards(target):
    target = Path(target)
    if target.is_dir():
        files = sorted(target.rglob("*.tdat"))
    else:
        files = [target]
    if not files:
        print(f"No .tdat files found at {target}")
        return 1

    total = 0
    pre = 0
    post = 0
    wdl_cnt = Counter()
    left_hist = Counter()
    seen_pos = set()
    score_by_wdl = {0: [], 1: [], 2: []}
    wk_hist = Counter()
    bk_hist = Counter()
    abs_scores = []
    samples_for_display = []
    rng = random.Random(42)

    def sq_name(sq):
        if 0 <= sq < 64:
            return "abcdefgh"[sq & 7] + str((sq >> 3) + 1)
        return str(sq)

    for f in files:
        size = f.stat().st_size
        if size % RECORD_SIZE != 0:
            print(f"ERROR: {f.name} size {size} is not a multiple of {RECORD_SIZE} bytes!")
            return 1
        n = size // RECORD_SIZE
        total += n
        with f.open("rb") as fh:
            data = fh.read()
        for off in range(0, len(data), RECORD_SIZE):
            raw = data[off : off + RECORD_SIZE]
            occ, pcs, score, stm, left, wdl, _, wk_sq, bk_sq = struct.unpack(RECORD_FMT, raw)
            if left > 0:
                pre += 1
            else:
                post += 1
            wdl_cnt[wdl] += 1
            left_hist[left] += 1
            seen_pos.add((occ, pcs, stm, left))
            if wdl in score_by_wdl and len(score_by_wdl[wdl]) < 200000:
                score_by_wdl[wdl].append(score)
            wk_hist[wk_sq] += 1
            bk_hist[bk_sq] += 1
            if len(abs_scores) < 200000:
                abs_scores.append(abs(score))
            if len(samples_for_display) < 3:
                samples_for_display.append(raw)
            elif rng.random() < 0.001:
                samples_for_display[rng.randrange(3)] = raw

    print(f"=== DATAGEN SHARD AUDIT: {len(files)} file(s), {total:,} samples ({total * RECORD_SIZE / (1024*1024):.2f} MB) ===")
    if total == 0:
        return 0
    print(f"  Pre-drop (left>0):  {pre:,} ({pre * 100.0 / total:.1f}%)")
    print(f"  Post-drop (left=0): {post:,} ({post * 100.0 / total:.1f}%)")
    print(
        f"  Unique positions:   {len(seen_pos):,} ({len(seen_pos) * 100.0 / total:.2f}%)"
    )
    print(
        f"  WDL (White POV):    W={wdl_cnt[2]:,} ({wdl_cnt[2]*100/total:.1f}%) | "
        f"D={wdl_cnt[1]:,} ({wdl_cnt[1]*100/total:.1f}%) | "
        f"L={wdl_cnt[0]:,} ({wdl_cnt[0]*100/total:.1f}%)"
    )
    if abs_scores:
        print(f"  |score| cp:         mean={statistics.mean(abs_scores):.1f}, median={statistics.median(abs_scores):.1f}, max={max(abs_scores)}")
    mean_w = f"{statistics.mean(score_by_wdl[2]):+.1f}" if score_by_wdl[2] else "n/a"
    mean_d = f"{statistics.mean(score_by_wdl[1]):+.1f}" if score_by_wdl[1] else "n/a"
    mean_l = f"{statistics.mean(score_by_wdl[0]):+.1f}" if score_by_wdl[0] else "n/a"
    print(f"  mean score by WDL:  1-0={mean_w} cp | 1/2={mean_d} cp | 0-1={mean_l} cp")
    top_wk = ", ".join(f"{sq_name(k)}:{v*100/total:.1f}%" for k, v in wk_hist.most_common(5))
    top_bk = ", ".join(f"{sq_name(k)}:{v*100/total:.1f}%" for k, v in bk_hist.most_common(5))
    print(f"  top White King sqs: {top_wk}")
    print(f"  top Black King sqs: {top_bk}")
    top_left = ", ".join(f"{k}:{v}" for k, v in sorted(left_hist.items()))
    print(f"  left histogram:     {top_left}")

    print("\n--- Sample Decoded Positions ---")
    for i, raw in enumerate(samples_for_display, 1):
        s = decode_sample(raw)
        stm_s = "W" if s["stm"] == 0 else "B"
        wdl_s = {2: "1-0", 1: "1/2", 0: "0-1"}.get(s["wdl"], "?")
        print(
            f"\nSample #{i}: stm={stm_s} left={s['left']} score={s['score']:+d}cp wdl={wdl_s} "
            f"wk={s['wk_sq']} bk={s['bk_sq']} phase={s['phase']}"
        )
        print(render_ascii(s))
    return 0


def run_workers(args):
    engine = Path(args.engine).resolve()
    if not engine.exists():
        print(f"ERROR: engine binary not found: {engine}")
        return 1
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    for net in (args.before_net, args.six_net):
        if net and not Path(net).is_file():
            print(f"ERROR: net not found: {net}")
            return 1
    existing = sorted(out_dir.glob("shard_*.tdat"))
    if existing and not args.overwrite:
        print(f"ERROR: {out_dir} already has {len(existing)} shard(s). Use a new --out folder "
              f"(and a new --seed) or pass --overwrite.")
        return 1

    w = max(1, args.workers)
    base_n = args.positions // w
    rem = args.positions % w

    lock = threading.Lock()
    stats = [
        {"games": 0, "positions": 0, "pre": 0, "post": 0, "w": 0, "d": 0, "l": 0, "done": False}
        for _ in range(w)
    ]
    procs = []
    threads = []
    stop_flag = threading.Event()

    def reader(idx, proc):
        for line in proc.stdout:
            s = line.strip()
            if s.startswith("datagen progress") or s.startswith("datagen done"):
                kv = dict(KV_RE.findall(s))
                with lock:
                    st = stats[idx]
                    for k in ("games", "positions", "pre", "post", "w", "d", "l"):
                        if k in kv:
                            st[k] = int(kv[k])
                    if s.startswith("datagen done"):
                        st["done"] = True
            elif s.startswith("datagen error"):
                print(f"[worker {idx:02d}] {s}", flush=True)
            elif s.startswith("info string") and "NNUE" in s:
                if idx == 0 or "loaded" not in s:
                    print(f"[worker {idx:02d}] {s}", flush=True)

    def handle_sig(signum, frame):
        if not stop_flag.is_set():
            print("\nInterrupt received — stopping workers cleanly (flushed shards preserved)...", flush=True)
            stop_flag.set()
            for p in procs:
                try:
                    p.terminate()
                except Exception:
                    pass

    signal.signal(signal.SIGINT, handle_sig)
    t0 = time.monotonic()
    print(
        f"Launching {w} datagen worker(s): target={args.positions:,} pos | nodes={args.nodes} | "
        f"mode={args.mode} | randplies={args.randplies} | hash={args.hash}MB | out={out_dir}",
        flush=True,
    )

    for i in range(w):
        n_i = base_n + (1 if i < rem else 0)
        if n_i == 0:
            stats[i]["done"] = True
            continue
        shard = out_dir / f"shard_{i:02d}.tdat"
        cmd = [
            "datagen",
            "out", str(shard),
            "positions", str(n_i),
            "nodes", str(args.nodes),
            "seed", str(args.seed + i * 1000003),
            "hash", str(args.hash),
            "randplies", str(args.randplies),
            "mode", args.mode,
        ]
        # With nets, options must be set before datagen runs, so drive the engine over stdin.
        nets = [(name, path) for name, path in (("BeforeNNUE", args.before_net), ("SixNNUE", args.six_net)) if path]
        p = subprocess.Popen(
            [str(engine)] + ([] if nets else cmd),
            stdin=subprocess.PIPE if nets else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if nets:
            script = "setoption name UCI_Variant value trapdoor\n"
            script += "".join(f"setoption name {name} value {Path(path).resolve()}\n" for name, path in nets)
            p.stdin.write(script + " ".join(cmd) + "\nquit\n")
            p.stdin.close()
        procs.append(p)
        th = threading.Thread(target=reader, args=(i, p), daemon=True)
        th.start()
        threads.append(th)

    last_print = 0.0
    try:
        while any(p.poll() is None for p in procs):
            time.sleep(0.5)
            now = time.monotonic()
            if now - last_print >= 5.0:
                last_print = now
                elapsed = max(0.001, now - t0)
                with lock:
                    pos = sum(s["positions"] for s in stats)
                    games = sum(s["games"] for s in stats)
                    pre = sum(s["pre"] for s in stats)
                    post = sum(s["post"] for s in stats)
                    ww = sum(s["w"] for s in stats)
                    dd = sum(s["d"] for s in stats)
                    ll = sum(s["l"] for s in stats)
                rate = pos / elapsed
                eta = (args.positions - pos) / rate if rate > 0 else 0
                mb = pos * RECORD_SIZE / (1024 * 1024)
                gtot = max(1, ww + dd + ll)
                print(
                    f"[{elapsed:5.0f}s] {pos:,}/{args.positions:,} ({pos*100/args.positions:5.1f}%) | "
                    f"{rate:,.0f} pos/s | games={games:,} | pre/post={pre:,}/{post:,} | "
                    f"WDL={ww*100/gtot:.0f}/{dd*100/gtot:.0f}/{ll*100/gtot:.0f}% | "
                    f"{mb:.1f} MB | ETA {eta:.0f}s",
                    flush=True,
                )
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        for th in threads:
            th.join(timeout=2)

    elapsed = max(0.001, time.monotonic() - t0)
    with lock:
        pos = sum(s["positions"] for s in stats)
        games = sum(s["games"] for s in stats)
        pre = sum(s["pre"] for s in stats)
        post = sum(s["post"] for s in stats)
        ww = sum(s["w"] for s in stats)
        dd = sum(s["d"] for s in stats)
        ll = sum(s["l"] for s in stats)
    mb = pos * RECORD_SIZE / (1024 * 1024)
    gtot = max(1, ww + dd + ll)
    print(
        f"\nDONE in {elapsed:.1f}s: {pos:,} positions ({pos/elapsed:,.0f} pos/s) | "
        f"games={games:,} | pre/post={pre:,}/{post:,} | "
        f"WDL={ww*100/gtot:.1f}/{dd*100/gtot:.1f}/{ll*100/gtot:.1f}% | {mb:.2f} MB in {out_dir}",
        flush=True,
    )
    return 0 if not stop_flag.is_set() else 130


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--inspect", type=Path, help="Inspect existing .tdat file or directory instead of generating")
    parser.add_argument("--engine", type=Path, default=default_engine())
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--positions", type=int, default=1000000)
    parser.add_argument("--nodes", type=int, default=5000)
    parser.add_argument("--hash", type=int, default=1)
    parser.add_argument("--randplies", type=int, default=6)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--mode", choices=("predrop", "early", "both", "postdrop"), default="both")
    parser.add_argument("--out", type=Path, default=Path("shards"))
    parser.add_argument("--overwrite", action="store_true", help="Allow replacing shards in --out")
    parser.add_argument("--before-net", type=Path, help="Pre-drop TDNN net for the search (gen 2+ data)")
    parser.add_argument("--six-net", type=Path, help="Post-drop TDNN net for the search")
    args = parser.parse_args()

    if args.inspect:
        sys.exit(inspect_shards(args.inspect))
    sys.exit(run_workers(args))


if __name__ == "__main__":
    main()
