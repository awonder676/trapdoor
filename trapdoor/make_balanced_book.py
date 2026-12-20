"""Build a large, balanced Trapdoor opening book for engine matches.

Each candidate line is played from the start: at every ply the engine's top MultiPV moves are
searched at a shallow depth and one is chosen at random among those within --margin cp of the
best, so openings are varied but sensible. The final position is then scored with a deeper
search and kept only when its White-POV eval is inside [--lo, --hi]. Duplicate positions are
dropped. Output is the JSON list format fast_match.py --book reads.

Example (96-core box):
  python3 trapdoor/make_balanced_book.py --engine ./trapdoor_datagen --workers 90 \\
      --target 3000 --plies 8 --lo -100 --hi 100 --out trapdoor/book_balanced.json
"""
import argparse
from collections import Counter
import json
from multiprocessing import get_context
from pathlib import Path
import random
import subprocess
import sys
import time

_prober = None


class Prober:
    def __init__(self, binary, hash_mb=16):
        self.proc = subprocess.Popen(
            [str(binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), text=True, bufsize=1)
        self.send("uci")
        self.until("uciok")
        for cmd in ("setoption name UCI_Variant value trapdoor", "setoption name Threads value 1",
                    f"setoption name Hash value {hash_mb}"):
            self.send(cmd)
        self.new_game()

    def send(self, cmd):
        self.proc.stdin.write(cmd + "\n")
        self.proc.stdin.flush()

    def until(self, prefix, callback=None):
        for line in self.proc.stdout:
            s = line.strip()
            if s.startswith(prefix):
                return s
            if callback:
                callback(s)
        raise RuntimeError(f"Engine exited waiting for {prefix}")

    def new_game(self):
        self.send("ucinewgame")
        self.send("isready")
        self.until("readyok")

    def position(self, moves):
        self.send("position startpos" + (" moves " + " ".join(moves) if moves else ""))

    def state(self, moves):
        self.position(moves)
        self.send("trapstate")
        _, fen, _key, plies, check, _reason, result, *choices = self.until("trapstate\t").split("\t")
        return fen, int(plies), check == "1", result, [c.split(":")[0] for c in choices]

    def search(self, moves, depth, multipv=1):
        """Side-to-move scores at the final depth: [(move, kind, value)] in MultiPV order."""
        self.send(f"setoption name MultiPV value {multipv}")
        self.position(moves)
        self.send(f"go depth {depth}")
        rows = {}

        def seen(s):
            if not s.startswith("info depth ") or " pv " not in s or " score " not in s:
                return
            w = s.split()
            if "lowerbound" in w or "upperbound" in w:
                return
            rank = int(w[w.index("multipv") + 1]) if "multipv" in w else 1
            i = w.index("score")
            rows[rank] = (int(w[w.index("depth") + 1]), w[w.index("pv") + 1], w[i + 1], int(w[i + 2]))

        self.until("bestmove ", seen)
        return [(mv, kind, val) for _, mv, kind, val in (rows[r] for r in sorted(rows))]

    def close(self):
        try:
            self.send("quit")
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()


def _init(binary):
    global _prober
    _prober = Prober(binary)


def make_line(job):
    """Play one candidate opening and score it. Returns a dict or a rejection reason string."""
    seed, a = job
    rng = random.Random(seed)
    p = _prober
    p.new_game()
    moves = []
    for _ in range(a["plies"]):
        fen, left, check, result, legal = p.state(moves)
        if result != "*" or not legal:
            return "game_over"
        if left == 0:
            return "dropped"
        rows = p.search(moves, a["pick_depth"], multipv=min(a["multipv"], len(legal)))
        rows = [(mv, val) for mv, kind, val in rows if kind == "cp"]
        if not rows:
            return "mate_score"
        best = rows[0][1]
        pool = [mv for mv, val in rows if best - val <= a["margin"]]
        moves.append(rng.choice(pool))
    fen, left, check, result, legal = p.state(moves)
    if result != "*" or not legal:
        return "game_over"
    if a["no_check"] and check:
        return "in_check"
    rows = p.search(moves, a["eval_depth"])
    if not rows or rows[0][1] != "cp":
        return "mate_score"
    stm_cp = rows[0][2]
    white_cp = stm_cp if fen.split()[1] == "w" else -stm_cp
    return {"moves": " ".join(moves), "eval_cp": white_cp, "ply": len(moves), "fen": fen}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--target", type=int, default=2000, help="Openings to keep")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--plies", type=int, default=8, help="Opening length in plies (must end before the drop)")
    parser.add_argument("--lo", type=int, default=-100, help="Lowest White-POV eval to keep (cp)")
    parser.add_argument("--hi", type=int, default=100, help="Highest White-POV eval to keep (cp)")
    parser.add_argument("--margin", type=int, default=60, help="Candidate moves within this many cp of the best")
    parser.add_argument("--multipv", type=int, default=6)
    parser.add_argument("--pick-depth", type=int, default=8)
    parser.add_argument("--eval-depth", type=int, default=14)
    parser.add_argument("--allow-check", action="store_true", help="Keep openings that end in check")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.plies <= 23:
        parser.error("--plies must be 1..23 so the opening ends before the rim drop")
    if args.lo > args.hi:
        parser.error("--lo must not exceed --hi")

    settings = dict(plies=args.plies, margin=args.margin, multipv=args.multipv, pick_depth=args.pick_depth,
                    eval_depth=args.eval_depth, no_check=not args.allow_check)
    kept, seen, rejected, all_evals = [], set(), Counter(), []
    engine = str(args.engine.resolve())
    t0 = time.monotonic()
    next_seed = args.seed * 1_000_003
    batch = max(args.workers * 4, 64)
    print(f"Building {args.target} openings ({args.plies} plies, eval in [{args.lo:+d}, {args.hi:+d}] cp, "
          f"eval depth {args.eval_depth}) with {args.workers} workers...", flush=True)
    with get_context("spawn").Pool(args.workers, initializer=_init, initargs=(engine,)) as pool:
        while len(kept) < args.target:
            jobs = [(next_seed + i, settings) for i in range(batch)]
            next_seed += batch
            for res in pool.imap_unordered(make_line, jobs):
                if isinstance(res, str):
                    rejected[res] += 1
                    continue
                all_evals.append(res["eval_cp"])
                key = " ".join(res["fen"].split()[:4])
                if key in seen:
                    rejected["duplicate"] += 1
                elif not args.lo <= res["eval_cp"] <= args.hi:
                    rejected["outside_band"] += 1
                    seen.add(key)
                elif len(kept) < args.target:
                    seen.add(key)
                    kept.append(res)
            tried = len(all_evals) + sum(v for k, v in rejected.items() if k not in ("duplicate", "outside_band"))
            print(f"[{time.monotonic() - t0:6.0f}s] kept {len(kept):,}/{args.target:,} | tried {tried:,} | "
                  f"rejected {dict(rejected)}", flush=True)
            if tried > 50 * args.target and len(kept) < args.target // 10:
                print("Too few candidates fall inside the band; widen --lo/--hi or change --plies.", flush=True)
                break

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(kept, indent=1) + "\n", encoding="utf-8")
    evals = sorted(all_evals)
    if evals:
        q = lambda f: evals[min(len(evals) - 1, int(f * len(evals)))]
        print(f"\nAll scored candidates ({len(evals):,}): median {q(.5):+d} cp, "
              f"10-90% [{q(.1):+d}, {q(.9):+d}] cp", flush=True)
        for lo, hi in ((-10**6, -200), (-200, -100), (-100, -50), (-50, 0), (0, 50), (50, 100), (100, 200),
                       (200, 10**6)):
            n = sum(lo <= e < hi for e in evals)
            label = (f"< {hi:+d}" if lo == -10**6 else f">= {lo:+d}" if hi == 10**6 else f"{lo:+d}..{hi:+d}")
            print(f"  {label:>12s} cp: {n * 100 / len(evals):5.1f}%", flush=True)
    if kept:
        k = sorted(e["eval_cp"] for e in kept)
        print(f"Kept {len(kept):,} openings, median eval {k[len(k) // 2]:+d} cp -> {args.out}", flush=True)
    return 0 if len(kept) >= args.target else 1


if __name__ == "__main__":
    sys.exit(main())
