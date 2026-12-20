"""Fast persistent-process Trapdoor self-play match runner with Fischer clock & Pentanomial/SPRT stats."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import math
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
from time import perf_counter

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
DEPS = HERE.parent / "dependencies"
if DEPS.exists() and str(DEPS) not in sys.path:
    sys.path.insert(0, str(DEPS))

from match import opening_set  # noqa: E402

NODES_TIME_RE = re.compile(r"\bnodes (\d+)\b.*\btime (\d+)\b")
NODES_RE = re.compile(r"\bnodes (\d+)\b")


class PersistentEngine:
    def __init__(self, binary, threads=1, hash_mb=64, overhead_ms=50):
        self.binary = Path(binary)
        self.proc = subprocess.Popen(
            [str(self.binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            text=True,
            bufsize=1,
        )
        self.send("uci")
        self.until("uciok")
        self.send("setoption name UCI_Variant value trapdoor")
        self.send(f"setoption name Threads value {threads}")
        self.send(f"setoption name Hash value {hash_mb}")
        self.send(f"setoption name Move Overhead value {overhead_ms}")
        self.new_game()

    def send(self, cmd):
        self.proc.stdin.write(cmd + "\n")
        self.proc.stdin.flush()

    def until(self, prefix, on_line=None):
        for line in self.proc.stdout:
            s = line.strip()
            if s.startswith(prefix):
                return s
            if on_line:
                on_line(s)
        rc = self.proc.wait()
        raise RuntimeError(f"Engine {self.binary.name} exited waiting for {prefix} (rc={rc})")

    def new_game(self):
        self.send("setoption name Clear Hash")
        self.send("ucinewgame")
        self.send("isready")
        self.until("readyok")

    def position(self, moves):
        if moves:
            self.send("position startpos moves " + " ".join(moves))
        else:
            self.send("position startpos")

    def state(self, moves):
        self.position(moves)
        self.send("trapstate")
        line = self.until("trapstate\t")
        parts = line.split("\t")
        _, fen, key, plies, check, reason, result, *choices = parts
        return {
            "fen": fen,
            "key": key,
            "left": int(plies),
            "check": check == "1",
            "reason": reason,
            "result": result,
            "legal": dict(pair.split(":") for pair in choices),
        }

    def go_tc(self, wtime, btime, winc, binc):
        lines = []
        t0 = perf_counter()
        self.send(
            f"go wtime {max(1, int(wtime))} btime {max(1, int(btime))} "
            f"winc {max(0, int(winc))} binc {max(0, int(binc))}"
        )
        best_line = self.until("bestmove ", lines.append)
        elapsed_ms = (perf_counter() - t0) * 1000.0
        best = best_line.split()[1]
        nodes = 0
        search_ms = 0
        for ln in reversed(lines):
            m = NODES_TIME_RE.search(ln)
            if m:
                nodes = int(m.group(1))
                search_ms = int(m.group(2))
                break
            m2 = NODES_RE.search(ln)
            if m2 and nodes == 0:
                nodes = int(m2.group(1))
        return best, elapsed_ms, nodes, search_ms

    def close(self):
        try:
            if self.proc.poll() is None:
                self.send("quit")
                self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()
            self.proc.wait()
        finally:
            try:
                self.proc.stdin.close()
                self.proc.stdout.close()
            except Exception:
                pass


def parse_tc(tc_str):
    parts = tc_str.split("+")
    base_s = float(parts[0])
    inc_s = float(parts[1]) if len(parts) > 1 else 0.0
    return int(round(base_s * 1000)), int(round(inc_s * 1000))


def play_game(cand_eng, base_eng, opening, cand_color, base_ms, inc_ms, grace_ms=500):
    """Play one game. cand_color: 0 if cand plays White, 1 if cand plays Black."""
    cand_eng.new_game()
    base_eng.new_game()

    moves = opening.split()
    plies = sum(m[:2] != m[2:4] for m in moves)
    rem_ms = [float(base_ms), float(base_ms)]
    stats = {
        "cand": {"nodes": 0, "time_ms": 0.0, "search_ms": 0, "moves": 0},
        "base": {"nodes": 0, "time_ms": 0.0, "search_ms": 0, "moves": 0},
    }
    reason = "limit"
    result = "1/2-1/2"
    timeout_flag = False

    while True:
        stm = plies % 2  # 0 = White, 1 = Black
        is_cand = (stm == cand_color)
        eng = cand_eng if is_cand else base_eng
        role = "cand" if is_cand else "base"

        state = eng.state(moves)
        if state["result"] != "*":
            result = state["result"]
            reason = state["reason"]
            break
        if plies >= 600:
            result = "1/2-1/2"
            reason = "limit"
            break

        eng.position(moves)
        best, elapsed_ms, nodes, search_ms = eng.go_tc(rem_ms[0], rem_ms[1], inc_ms, inc_ms)
        rem_ms[stm] -= elapsed_ms
        stats[role]["nodes"] += nodes
        stats[role]["time_ms"] += elapsed_ms
        stats[role]["search_ms"] += search_ms
        stats[role]["moves"] += 1

        if rem_ms[stm] < -grace_ms:
            timeout_flag = True
            reason = "timeout"
            result = "0-1" if stm == 0 else "1-0"
            break

        if best not in state["legal"]:
            raise RuntimeError(
                f"Illegal move {best!r} by {role} ({eng.binary.name}) at ply {plies}; "
                f"fen={state['fen']}; moves={' '.join(moves)}"
            )

        moves.append(best)
        if best[:2] != best[2:4]:
            rem_ms[stm] += inc_ms
            plies += 1
        # Free promotion (best[:2] == best[2:4]): same side moves again, no increment added yet.

    if result == "1/2-1/2":
        score_str = "D"
        pts = 0.5
    elif result == ("1-0" if cand_color == 0 else "0-1"):
        score_str = "W"
        pts = 1.0
    else:
        score_str = "L"
        pts = 0.0

    return {
        "opening": opening,
        "cand_color": "white" if cand_color == 0 else "black",
        "score": score_str,
        "points": pts,
        "result": result,
        "reason": reason,
        "timeout": timeout_flag,
        "plies": plies,
        "num_actions": len(moves),
        "stats": stats,
        "moves": " ".join(moves),
    }


def logistic_elo(p):
    if p <= 0.0:
        return -999.0
    if p >= 1.0:
        return 999.0
    return -400.0 * math.log10(1.0 / p - 1.0)


def expected_score(elo):
    return 1.0 / (1.0 + 10.0 ** (-elo / 400.0))


def pentanomial_stats(penta, elo0=0.0, elo1=15.0):
    """Compute score, Elo +/- 95% CI, and normalized Pentanomial SPRT LLR."""
    # penta = [LL, LD, DD/WL, WD, WW] for pair sums [0.0, 0.5, 1.0, 1.5, 2.0]
    n = sum(penta)
    if n == 0:
        return {}
    xs = [0.0, 0.25, 0.5, 0.75, 1.0]
    mean = sum(c * x for c, x in zip(penta, xs)) / n
    var = sum(c * (x - mean) ** 2 for c, x in zip(penta, xs)) / n
    # Regularized variance so SPRT LLR stays finite on tiny samples
    var_reg = max(var, 1e-6)
    se = math.sqrt(var_reg / n)
    p_lo = max(1e-6, min(1 - 1e-6, mean - 1.95996 * se))
    p_hi = max(1e-6, min(1 - 1e-6, mean + 1.95996 * se))
    elo = logistic_elo(mean)
    elo_lo = logistic_elo(p_lo)
    elo_hi = logistic_elo(p_hi)

    # Gaussian-approx Pentanomial SPRT LLR on normalized mean score
    s0 = expected_score(elo0)
    s1 = expected_score(elo1)
    llr = n * ((mean - s0) ** 2 - (mean - s1) ** 2) / (2.0 * var_reg)
    # Fix sign: LLR = log(L(s1)/L(s0)) = ((mean - s0)^2 - (mean - s1)^2) * n / (2*var)
    # If mean == s1, LLR > 0; if mean == s0, LLR < 0.
    return {
        "pairs": n,
        "games": 2 * n,
        "pentanomial": penta,
        "score": round(mean, 5),
        "elo": round(elo, 2),
        "elo_ci95_lo": round(elo_lo, 2),
        "elo_ci95_hi": round(elo_hi, 2),
        "elo_err": round((elo_hi - elo_lo) / 2.0, 2),
        "sprt_llr": round(llr, 3),
        "sprt_bounds": [-2.944, 2.944],
        "sprt_h0_h1": [elo0, elo1],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cand", type=Path, required=True)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--tc", type=str, default="10+0.1")
    parser.add_argument("--pairs", type=int, default=50, help="Number of paired openings (2 games each)")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--hash", type=int, default=64)
    parser.add_argument("--overhead", type=int, default=50)
    parser.add_argument("--suite", choices=("legacy", "dev", "confirm", "time", "deep"), default="dev")
    parser.add_argument("--book", type=Path, help="JSON opening book from make_book.py (overrides --suite)")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    base_ms, inc_ms = parse_tc(args.tc)
    if args.book:
        book_entries = json.loads(args.book.read_text())
        all_openings = [e["moves"] if isinstance(e, dict) else str(e) for e in book_entries]
    else:
        all_openings = opening_set(args.suite)
    openings = [all_openings[i % len(all_openings)] for i in range(args.pairs)]

    # Pre-spawn persistent engine pairs into a worker pool queue
    slot_queue = queue.Queue()
    slots = []
    for _ in range(args.jobs):
        pair = (
            PersistentEngine(args.cand, threads=1, hash_mb=args.hash, overhead_ms=args.overhead),
            PersistentEngine(args.base, threads=1, hash_mb=args.hash, overhead_ms=args.overhead),
        )
        slots.append(pair)
        slot_queue.put(pair)

    print_lock = threading.Lock()
    print(
        f"Starting {args.pairs} pairs ({2 * args.pairs} games): "
        f"{args.cand.name} vs {args.base.name} | TC={args.tc} | Hash={args.hash}MB | Jobs={args.jobs} | "
        f"Book={args.book.name if args.book else args.suite}",
        flush=True,
    )
    t_start = perf_counter()

    def run_pair(idx, opening):
        cand_eng, base_eng = slot_queue.get()
        try:
            g0 = play_game(cand_eng, base_eng, opening, 0, base_ms, inc_ms)
            g1 = play_game(cand_eng, base_eng, opening, 1, base_ms, inc_ms)
            return idx, g0, g1
        finally:
            slot_queue.put((cand_eng, base_eng))

    games = []
    wdl = Counter()
    reasons = Counter()
    penta = [0, 0, 0, 0, 0]  # LL, LD, DD/WL, WD, WW
    totals = {
        "cand": {"nodes": 0, "time_ms": 0.0, "search_ms": 0, "moves": 0},
        "base": {"nodes": 0, "time_ms": 0.0, "search_ms": 0, "moves": 0},
    }
    timeouts = 0

    try:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = [pool.submit(run_pair, i, op) for i, op in enumerate(openings)]
            done_pairs = 0
            for fut in as_completed(futures):
                idx, g0, g1 = fut.result()
                done_pairs += 1
                pair_pts = g0["points"] + g1["points"]
                penta[int(round(pair_pts * 2))] += 1
                for g in (g0, g1):
                    games.append(g)
                    wdl[g["score"]] += 1
                    reasons[g["reason"]] += 1
                    if g["timeout"]:
                        timeouts += 1
                    for role in ("cand", "base"):
                        for k in ("nodes", "time_ms", "search_ms", "moves"):
                            totals[role][k] += g["stats"][role][k]
                ps = pentanomial_stats(penta)
                elapsed = perf_counter() - t_start
                cand_nps = int(totals["cand"]["nodes"] / max(0.001, totals["cand"]["time_ms"] / 1000.0))
                base_nps = int(totals["base"]["nodes"] / max(0.001, totals["base"]["time_ms"] / 1000.0))
                with print_lock:
                    print(
                        f"[{done_pairs:3d}/{args.pairs}] pair={idx+1:2d} ({g0['score']}{g1['score']}) "
                        f"W/D/L={wdl['W']}/{wdl['D']}/{wdl['L']} "
                        f"P={penta} Elo={ps['elo']:+.1f}+/-{ps['elo_err']:.1f} "
                        f"LLR={ps['sprt_llr']:+.2f} "
                        f"NPS={cand_nps//1000}k/{base_nps//1000}k "
                        f"TO={timeouts} {elapsed:.1f}s",
                        flush=True,
                    )
    finally:
        for cand_eng, base_eng in slots:
            cand_eng.close()
            base_eng.close()

    total_elapsed = perf_counter() - t_start
    ps = pentanomial_stats(penta)
    cand_nps = int(totals["cand"]["nodes"] / max(0.001, totals["cand"]["time_ms"] / 1000.0))
    base_nps = int(totals["base"]["nodes"] / max(0.001, totals["base"]["time_ms"] / 1000.0))
    cand_snps = int(totals["cand"]["nodes"] / max(0.001, totals["cand"]["search_ms"] / 1000.0))
    base_snps = int(totals["base"]["nodes"] / max(0.001, totals["base"]["search_ms"] / 1000.0))

    summary = {
        "candidate": {"name": args.cand.name, "sha256": hashlib.sha256(args.cand.read_bytes()).hexdigest()},
        "baseline": {"name": args.base.name, "sha256": hashlib.sha256(args.base.read_bytes()).hexdigest()},
        "tc": args.tc,
        "hash_mb": args.hash,
        "jobs": args.jobs,
        "suite": args.suite,
        "elapsed_s": round(total_elapsed, 2),
        "wdl": {"W": wdl["W"], "D": wdl["D"], "L": wdl["L"]},
        "reasons": dict(reasons),
        "timeouts": timeouts,
        "stats": ps,
        "avg_nps_wall": {"cand": cand_nps, "base": base_nps},
        "avg_nps_engine": {"cand": cand_snps, "base": base_snps},
        "total_moves": {"cand": totals["cand"]["moves"], "base": totals["base"]["moves"]},
    }
    print("\n=== SUMMARY ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        payload = {"summary": summary, "games": games}
        args.out.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"Saved report to {args.out}", flush=True)


if __name__ == "__main__":
    main()
