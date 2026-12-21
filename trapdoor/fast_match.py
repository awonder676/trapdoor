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
DEPTH_RE = re.compile(r"\bdepth (\d+)\b")
SCORE_RE = re.compile(r"\bscore (cp|mate) (-?\d+)\b")


class PersistentEngine:
    def __init__(self, binary, threads=1, hash_mb=64, overhead_ms=50, extra_options=None):
        self.binary = Path(binary).resolve()  # "./engine" must not be looked up on PATH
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
        for opt_kv in (extra_options or []):
            if "=" not in opt_kv:
                raise ValueError(f"Expected Name=Value for option, got {opt_kv!r}")
            name, value = opt_kv.split("=", 1)
            self.send(f"setoption name {name.strip()} value {value.strip()}")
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

    def go_tc(self, wtime, btime, winc, binc, fixed_nodes=0):
        lines = []
        t0 = perf_counter()
        if fixed_nodes > 0:
            self.send(f"go nodes {fixed_nodes}")
        else:
            self.send(
                f"go wtime {max(1, int(wtime))} btime {max(1, int(btime))} "
                f"winc {max(0, int(winc))} binc {max(0, int(binc))}"
            )
        best_line = self.until("bestmove ", lines.append)
        elapsed_ms = (perf_counter() - t0) * 1000.0
        best = best_line.split()[1]
        nodes = 0
        search_ms = 0
        depth = 0
        stype = ""
        score = 0
        for ln in reversed(lines):
            if nodes == 0:
                m = NODES_TIME_RE.search(ln)
                if m:
                    nodes = int(m.group(1))
                    search_ms = int(m.group(2))
                else:
                    m2 = NODES_RE.search(ln)
                    if m2:
                        nodes = int(m2.group(1))
            if depth == 0:
                md = DEPTH_RE.search(ln)
                if md:
                    depth = int(md.group(1))
            if not stype:
                ms = SCORE_RE.search(ln)
                if ms:
                    stype = ms.group(1)
                    score = int(ms.group(2))
            if nodes and depth and stype:
                break
        return best, elapsed_ms, nodes, search_ms, {"depth": depth, "stype": stype, "score": score}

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


def play_game(
    cand_eng,
    base_eng,
    opening,
    cand_color,
    base_ms,
    inc_ms,
    grace_ms=500,
    opening_idx=None,
    record_log=False,
    fixed_nodes=0,
):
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
    move_log = [] if record_log else None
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
        best, elapsed_ms, nodes, search_ms, info = eng.go_tc(
            rem_ms[0], rem_ms[1], inc_ms, inc_ms, fixed_nodes=fixed_nodes
        )
        if fixed_nodes == 0:
            rem_ms[stm] -= elapsed_ms
        stats[role]["nodes"] += nodes
        stats[role]["time_ms"] += elapsed_ms
        stats[role]["search_ms"] += search_ms
        stats[role]["moves"] += 1

        if record_log:
            move_log.append({
                "ply": plies,
                "side": "W" if stm == 0 else "B",
                "role": role,
                "move": best,
                "left": state["left"],
                "legal_n": len(state["legal"]),
                "depth": info["depth"],
                "stype": info["stype"],
                "score": info["score"],
                "nodes": nodes,
                "ms": round(elapsed_ms, 1),
                "rem_ms": round(rem_ms[stm], 1),
            })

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

    rec = {
        "opening": opening,
        "cand_color": "white" if cand_color == 0 else "black",
        "cand_name": cand_eng.binary.stem,
        "base_name": base_eng.binary.stem,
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
    if opening_idx is not None:
        rec["opening_idx"] = opening_idx
    if record_log:
        rec["move_log"] = move_log
    return rec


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


def parse_shard(shard_str, total):
    if not shard_str:
        return 1, total
    left, denom = shard_str.split("/")
    if int(denom) != total:
        raise ValueError(f"Shard denominator {denom} does not match total pairs {total}")
    if "-" in left:
        a, b = map(int, left.split("-", 1))
    else:
        a = b = int(left)
    if not (1 <= a <= b <= total):
        raise ValueError(f"Invalid shard range {shard_str} for total={total}")
    return a, b


def _fmt_score(stype, score):
    if stype == "mate":
        return f"#{score:+d}"
    if stype == "cp":
        return f"{score / 100.0:+.2f}"
    return "0.00"


def write_pgn(games, out_path, cand_name, base_name, tc, event="Trapdoor Match"):
    """Write PGN-formatted games with UCI moves and per-move eval/depth/clock comments."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(
        games,
        key=lambda g: (g.get("opening_idx", 0), 0 if g.get("cand_color") == "white" else 1),
    )
    blocks = []
    for g in ordered:
        w = cand_name if g["cand_color"] == "white" else base_name
        b = base_name if g["cand_color"] == "white" else cand_name
        headers = [
            f'[Event "{event}"]',
            '[Site "Local"]',
            f'[White "{w}"]',
            f'[Black "{b}"]',
            f'[Result "{g["result"]}"]',
            f'[Termination "{g["reason"]}"]',
            f'[TimeControl "{tc}"]',
            '[Variant "Trapdoor"]',
            f'[Opening "{g.get("opening", "")}"]',
            f'[OpeningIndex "{g.get("opening_idx", -1)}"]',
            f'[Plies "{g.get("plies", 0)}"]',
        ]
        opening_moves = g.get("opening", "").split()
        all_moves = g.get("moves", "").split()
        log_by_pos = {}
        if g.get("move_log"):
            for idx_m, entry in enumerate(g["move_log"]):
                log_by_pos[len(opening_moves) + idx_m] = entry

        tokens = []
        ply_counter = 0
        for i, mv in enumerate(all_moves):
            is_free_promo = len(mv) >= 4 and mv[:2] == mv[2:4]
            if ply_counter % 2 == 0 and (i == 0 or not is_free_promo or len(tokens) == 0 or not tokens[-1].endswith("}")):
                move_no = ply_counter // 2 + 1
                if not tokens or ply_counter % 2 == 0 and not (i > 0 and len(all_moves[i - 1]) >= 4 and all_moves[i - 1][:2] == all_moves[i - 1][2:4]):
                    tokens.append(f"{move_no}.")
            elif not tokens:
                tokens.append(f"{ply_counter // 2 + 1}...")
            tokens.append(mv)
            entry = log_by_pos.get(i)
            if entry:
                sc = _fmt_score(entry.get("stype", ""), entry.get("score", 0))
                d = entry.get("depth", 0)
                t_ms = entry.get("ms", 0.0)
                clk_s = entry.get("rem_ms", 0.0) / 1000.0
                tokens.append(f"{{{sc} d={d} t={t_ms:.0f}ms clk={clk_s:.1f}s}}")
            if not is_free_promo:
                ply_counter += 1
        tokens.append(g["result"])

        # Soft-wrap movetext at ~90 chars
        lines = []
        cur = ""
        for tok in tokens:
            if cur and len(cur) + 1 + len(tok) > 90:
                lines.append(cur)
                cur = tok
            else:
                cur = f"{cur} {tok}" if cur else tok
        if cur:
            lines.append(cur)
        blocks.append("\n".join(headers) + "\n\n" + "\n".join(lines) + "\n")

    out_path.write_text("\n".join(blocks), encoding="utf-8")


def _build_summary(cand_meta, base_meta, tc, hash_mb, jobs, book_label, elapsed_s, games, shard_label=None, suite_label=None):
    wdl = Counter()
    reasons = Counter()
    totals = {
        "cand": {"nodes": 0, "time_ms": 0.0, "search_ms": 0, "moves": 0},
        "base": {"nodes": 0, "time_ms": 0.0, "search_ms": 0, "moves": 0},
    }
    timeouts = 0
    by_idx = {}
    for g in games:
        wdl[g["score"]] += 1
        reasons[g["reason"]] += 1
        if g["timeout"]:
            timeouts += 1
        for role in ("cand", "base"):
            for k in ("nodes", "time_ms", "search_ms", "moves"):
                totals[role][k] += g["stats"][role][k]
        key = g.get("opening_idx", g.get("opening", ""))
        by_idx.setdefault(key, {})[g["cand_color"]] = g

    penta = [0, 0, 0, 0, 0]
    for pair in by_idx.values():
        if "white" in pair and "black" in pair:
            pair_pts = pair["white"]["points"] + pair["black"]["points"]
            penta[int(round(pair_pts * 2))] += 1

    ps = pentanomial_stats(penta)
    cand_nps = int(totals["cand"]["nodes"] / max(0.001, totals["cand"]["time_ms"] / 1000.0))
    base_nps = int(totals["base"]["nodes"] / max(0.001, totals["base"]["time_ms"] / 1000.0))
    cand_snps = int(totals["cand"]["nodes"] / max(0.001, totals["cand"]["search_ms"] / 1000.0))
    base_snps = int(totals["base"]["nodes"] / max(0.001, totals["base"]["search_ms"] / 1000.0))
    summary = {
        "candidate": cand_meta,
        "baseline": base_meta,
        "tc": tc,
        "hash_mb": hash_mb,
        "jobs": jobs,
        "book": book_label,
        "elapsed_s": round(elapsed_s, 2),
        "wdl": {"W": wdl["W"], "D": wdl["D"], "L": wdl["L"]},
        "reasons": dict(reasons),
        "timeouts": timeouts,
        "stats": ps,
        "avg_nps_wall": {"cand": cand_nps, "base": base_nps},
        "avg_nps_engine": {"cand": cand_snps, "base": base_snps},
        "total_moves": {"cand": totals["cand"]["moves"], "base": totals["base"]["moves"]},
    }
    if suite_label:
        summary["suite"] = suite_label
    if shard_label:
        summary["shard"] = shard_label
    return summary, wdl, penta, ps, cand_nps, base_nps, timeouts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cand", type=Path)
    parser.add_argument("--base", type=Path)
    parser.add_argument("--tc", type=str, default="10+0.1")
    parser.add_argument("--nodes", type=int, default=0, help="Fixed nodes per move (overrides --tc for pure eval test)")
    parser.add_argument("--sprt", action="store_true", help="Stop early when Pentanomial SPRT LLR crosses +/-2.944")
    parser.add_argument("--elo0", type=float, default=0.0, help="SPRT H0 Elo")
    parser.add_argument("--elo1", type=float, default=15.0, help="SPRT H1 Elo")
    parser.add_argument("--pairs", type=int, default=50, help="Number of paired openings (2 games each)")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--hash", type=int, default=64)
    parser.add_argument("--overhead", type=int, default=50)
    parser.add_argument("--cand-opt", action="append", default=[], help="Extra UCI option Name=Value for candidate")
    parser.add_argument("--base-opt", action="append", default=[], help="Extra UCI option Name=Value for baseline")
    parser.add_argument("--suite", choices=("legacy", "dev", "confirm", "time", "deep"), default="dev")
    parser.add_argument("--book", type=Path, help="JSON opening book from make_book.py (overrides --suite)")
    parser.add_argument("--shard", type=str, help="1-indexed inclusive pair range, e.g. 1-88/128")
    parser.add_argument("--merge", nargs="+", type=Path, help="Merge multiple shard JSON files")
    parser.add_argument("--pgn", type=Path, help="Export games to PGN with eval/depth/clock comments")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    if args.merge:
        by_key = {}
        cand_meta = None
        base_meta = None
        tc = None
        hash_mb = None
        book_label = None
        suite_label = None
        total_elapsed = 0.0
        for p in args.merge:
            data = json.loads(p.read_text(encoding="utf-8"))
            s = data["summary"]
            if cand_meta is None:
                cand_meta = s["candidate"]
                base_meta = s["baseline"]
                tc = s["tc"]
                hash_mb = s["hash_mb"]
                book_label = s.get("book") or s.get("suite")
                suite_label = s.get("suite")
            else:
                if s["tc"] != tc:
                    print(f"WARNING: TC mismatch in {p}: {s['tc']} != {tc}", flush=True)
                if s["candidate"]["sha256"] != cand_meta["sha256"]:
                    print(f"WARNING: candidate sha256 mismatch in {p}", flush=True)
                if s["baseline"]["sha256"] != base_meta["sha256"]:
                    print(f"WARNING: baseline sha256 mismatch in {p}", flush=True)
            total_elapsed += float(s.get("elapsed_s", 0.0))
            for g in data["games"]:
                k = (g.get("opening_idx", g.get("opening", "")), g["cand_color"])
                by_key[k] = g
        games = sorted(
            by_key.values(),
            key=lambda g: (g.get("opening_idx", 0), 0 if g["cand_color"] == "white" else 1),
        )
        summary, *_ = _build_summary(
            cand_meta, base_meta, tc, hash_mb, 0, book_label, total_elapsed, games,
            shard_label=f"merged({len(args.merge)})", suite_label=suite_label,
        )
        print(f"Merged {len(args.merge)} shard(s): {len(games)} games ({summary['stats'].get('pairs', 0)} complete pairs)", flush=True)
        print("\n=== SUMMARY ===", flush=True)
        print(json.dumps(summary, indent=2), flush=True)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps({"summary": summary, "games": games}, indent=2) + "\n", encoding="utf-8")
            print(f"Saved merged report to {args.out}", flush=True)
        if args.pgn:
            write_pgn(games, args.pgn, Path(cand_meta["name"]).stem, Path(base_meta["name"]).stem, tc)
            print(f"Saved merged PGN to {args.pgn}", flush=True)
        return

    if not args.cand or not args.base:
        parser.error("--cand and --base are required unless using --merge")

    base_ms, inc_ms = parse_tc(args.tc)
    if args.book:
        book_entries = json.loads(args.book.read_text(encoding="utf-8"))
        all_openings = [e["moves"] if isinstance(e, dict) else str(e) for e in book_entries]
        book_label = args.book.name
    else:
        all_openings = opening_set(args.suite)
        book_label = args.suite
    openings = [all_openings[i % len(all_openings)] for i in range(args.pairs)]
    lo, hi = parse_shard(args.shard, args.pairs)
    assigned_indices = list(range(lo - 1, hi))
    tasks = [(idx, color) for idx in assigned_indices for color in (0, 1)]
    n_workers = min(args.jobs, len(tasks))

    cand_meta = {"name": args.cand.name, "sha256": hashlib.sha256(args.cand.read_bytes()).hexdigest()}
    base_meta = {"name": args.base.name, "sha256": hashlib.sha256(args.base.read_bytes()).hexdigest()}

    # Pre-spawn persistent engine pairs into a worker pool queue
    slot_queue = queue.Queue()
    slots = []
    for _ in range(n_workers):
        pair = (
            PersistentEngine(args.cand, threads=1, hash_mb=args.hash, overhead_ms=args.overhead, extra_options=args.cand_opt),
            PersistentEngine(args.base, threads=1, hash_mb=args.hash, overhead_ms=args.overhead, extra_options=args.base_opt),
        )
        slots.append(pair)
        slot_queue.put(pair)

    print_lock = threading.Lock()
    print(
        f"Starting shard {lo}-{hi}/{args.pairs} ({len(assigned_indices)} pairs = {len(tasks)} games): "
        f"{args.cand.name} vs {args.base.name} | TC={args.tc} | Hash={args.hash}MB | Jobs={n_workers} | "
        f"Book={book_label}",
        flush=True,
    )
    t_start = perf_counter()

    stop_ev = threading.Event()

    def run_single(idx, color):
        if stop_ev.is_set():
            return idx, color, None
        cand_eng, base_eng = slot_queue.get()
        try:
            if stop_ev.is_set():
                return idx, color, None
            g = play_game(
                cand_eng,
                base_eng,
                openings[idx],
                color,
                base_ms,
                inc_ms,
                opening_idx=idx,
                record_log=bool(args.pgn),
                fixed_nodes=args.nodes,
            )
            return idx, color, g
        finally:
            slot_queue.put((cand_eng, base_eng))

    games = []
    pair_buf = {}
    wdl = Counter()
    reasons = Counter()
    penta = [0, 0, 0, 0, 0]  # LL, LD, DD/WL, WD, WW
    totals = {
        "cand": {"nodes": 0, "time_ms": 0.0, "search_ms": 0, "moves": 0},
        "base": {"nodes": 0, "time_ms": 0.0, "search_ms": 0, "moves": 0},
    }
    timeouts = 0
    done_pairs = 0
    done_games = 0

    try:
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futures = [pool.submit(run_single, idx, color) for idx, color in tasks]
            for fut in as_completed(futures):
                idx, color, g = fut.result()
                if g is None:
                    continue
                done_games += 1
                games.append(g)
                wdl[g["score"]] += 1
                reasons[g["reason"]] += 1
                if g["timeout"]:
                    timeouts += 1
                for role in ("cand", "base"):
                    for k in ("nodes", "time_ms", "search_ms", "moves"):
                        totals[role][k] += g["stats"][role][k]
                pair_buf.setdefault(idx, {})[color] = g

                if 0 in pair_buf[idx] and 1 in pair_buf[idx]:
                    g0, g1 = pair_buf[idx][0], pair_buf[idx][1]
                    done_pairs += 1
                    pair_pts = g0["points"] + g1["points"]
                    penta[int(round(pair_pts * 2))] += 1
                    ps = pentanomial_stats(penta, elo0=args.elo0, elo1=args.elo1)
                    elapsed = perf_counter() - t_start
                    cand_nps = int(totals["cand"]["nodes"] / max(0.001, totals["cand"]["time_ms"] / 1000.0))
                    base_nps = int(totals["base"]["nodes"] / max(0.001, totals["base"]["time_ms"] / 1000.0))
                    with print_lock:
                        print(
                            f"[{done_pairs:3d}/{len(assigned_indices)} pairs | {done_games:3d}/{len(tasks)}g] "
                            f"pair={idx+1:3d} ({g0['score']}{g1['score']}) "
                            f"W/D/L={wdl['W']}/{wdl['D']}/{wdl['L']} "
                            f"P={penta} Elo={ps['elo']:+.1f}+/-{ps['elo_err']:.1f} "
                            f"LLR={ps['sprt_llr']:+.2f} "
                            f"NPS={cand_nps//1000}k/{base_nps//1000}k "
                            f"TO={timeouts} {elapsed:.1f}s",
                            flush=True,
                        )
                    if args.sprt and done_pairs >= 20 and abs(ps["sprt_llr"]) >= 2.944:
                        verdict = "H1 ACCEPTED (PASS)" if ps["sprt_llr"] >= 2.944 else "H0 ACCEPTED (FAIL)"
                        with print_lock:
                            print(f"SPRT EARLY STOP at {done_pairs} pairs: {verdict} (LLR={ps['sprt_llr']:+.2f})", flush=True)
                        stop_ev.set()
                    # Checkpoint every 10 completed pairs
                    if args.out and done_pairs % 10 == 0:
                        args.out.parent.mkdir(parents=True, exist_ok=True)
                        ck_summary, *_ = _build_summary(
                            cand_meta, base_meta, args.tc, args.hash, n_workers, book_label,
                            elapsed, games, shard_label=f"{lo}-{hi}/{args.pairs}",
                            suite_label=None if args.book else args.suite,
                        )
                        args.out.write_text(
                            json.dumps({"summary": ck_summary, "games": games}, indent=2) + "\n",
                            encoding="utf-8",
                        )
    finally:
        for cand_eng, base_eng in slots:
            cand_eng.close()
            base_eng.close()

    total_elapsed = perf_counter() - t_start
    summary, *_ = _build_summary(
        cand_meta, base_meta, args.tc, args.hash, n_workers, book_label,
        total_elapsed, games, shard_label=f"{lo}-{hi}/{args.pairs}",
        suite_label=None if args.book else args.suite,
    )
    print("\n=== SUMMARY ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"summary": summary, "games": games}, indent=2) + "\n", encoding="utf-8")
        print(f"Saved report to {args.out}", flush=True)
    if args.pgn:
        write_pgn(games, args.pgn, args.cand.stem, args.base.stem, args.tc)
        print(f"Saved PGN to {args.pgn}", flush=True)


if __name__ == "__main__":
    main()
