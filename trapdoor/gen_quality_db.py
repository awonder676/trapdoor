"""Multi-worker Softmax-MultiPV Trapdoor game generator for building high-quality Opening Explorer DBs.

Two-phase move selection:
  1. Opening phase (plies 0..19, Moves 1-10):
     - MultiPV search (default 5 lines, 120k nodes)
     - Hard blunder guard: drops candidates > max_drop_cp (60 cp) below #1
     - Eval ceiling guard: skips noisy sampling if best or candidate |score| > max_abs_cp (200 cp)
     - Decaying softmax temperature: T=40 cp (Moves 1-4) -> T=22 cp (Moves 5-10)
  2. Drop & 6x6 phase (Move 11+):
     - MultiPV 1, deterministic best move (default 200k nodes)
     - Clean post-drop adjudication after ply 30 (|score| >= 600 cp for 4 plies, or <= 10 cp for 10 plies >= ply 70)

Opening mix:
  - Default 50% pure startpos + 50% weighted curated playable Trapdoor seeds.
  - Supports --extract-seeds <db> after an initial batch (e.g. 5k games) to extract the most
    interesting / high-performing lines for adaptive Phase 2 (--seeds-file).

Examples:
  # Phase 1: Generate 5,000 high-quality games on a 128-core Vast.ai box (~3-4 min):
  python3 trapdoor/gen_quality_db.py --engine ./v10_nnue --workers 128 --games 5000 \
      --pgn-out /workspace/db_5k.pgn --import-db /workspace/trapdoor_games.db

  # Inspect & extract top interesting/performing lines from the first 5k games:
  python3 trapdoor/gen_quality_db.py --extract-seeds /workspace/trapdoor_games.db \
      --out-seeds /workspace/seeds_5k.json --top 40

  # Phase 2: Generate 20,000 more games focusing 50% on those interesting lines:
  python3 trapdoor/gen_quality_db.py --engine ./v10_nnue --workers 128 --games 20000 \
      --seeds-file /workspace/seeds_5k.json --seed 5001 \
      --pgn-out /workspace/db_20k.pgn --import-db /workspace/trapdoor_games.db
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import random
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
DEPS = HERE.parent / "dependencies"
if DEPS.exists() and str(DEPS) not in sys.path:
    sys.path.insert(0, str(DEPS))

# Default weighted opening seeds (UCI move sequences, weight) — 50% of games use startpos, 50% sample from here.
DEFAULT_SEEDS = [
    ("d2d4 d7d5", 14),
    ("e2e4 e7e5", 14),
    ("e2e4 d7d5", 10),
    ("d2d4 g8f6", 10),
    ("e2e4 c7c5", 8),
    ("e2e4 e7e6", 8),
    ("d2d4 e7e6", 8),
    ("c2c4 e7e5", 6),
    ("c2c4 g8f6", 6),
    ("g1f3 d7d5", 6),
    ("g1f3 g8f6", 6),
    ("b1c3 d7d5", 6),
    ("d2d4 c7c5", 5),
    ("e2e4 c7c6", 5),
    ("e2e4 b8c6", 5),
    ("d2d4 d7d6", 5),
    ("c2c4 c7c5", 4),
    ("d2d4 b8c6", 4),
]

MULTIPV_RE = re.compile(r"\bmultipv (\d+)\b")
DEPTH_RE = re.compile(r"\bdepth (\d+)\b")
SCORE_RE = re.compile(r"\bscore (cp|mate) (-?\d+)\b")
PV_RE = re.compile(r"\bpv ([a-h][1-8][a-h][1-8][qrbn]?)")


class WorkerEngine:
    """Single-threaded persistent UCI engine optimized for fast MultiPV node-limited search."""

    def __init__(self, binary, hash_mb=16, before_net=None, six_net=None):
        self.binary = Path(binary).resolve()
        self.proc = subprocess.Popen(
            [str(self.binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            text=True,
            bufsize=1,
        )
        self._multipv = None
        self.send("uci")
        self.until("uciok")
        self.send("setoption name UCI_Variant value trapdoor")
        self.send("setoption name Threads value 1")
        self.send(f"setoption name Hash value {hash_mb}")
        if before_net:
            self.send(f"setoption name BeforeNNUE value {Path(before_net).resolve()}")
        if six_net:
            self.send(f"setoption name SixNNUE value {Path(six_net).resolve()}")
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
        raise RuntimeError(f"Engine exited waiting for {prefix} (rc={rc})")

    def new_game(self):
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
        parts = self.until("trapstate\t").split("\t")
        _, fen, key, plies, check, reason, result, *choices = parts
        return {
            "fen": fen,
            "left": int(plies),
            "check": check == "1",
            "reason": reason,
            "result": result,
            "legal": dict(pair.split(":") for pair in choices),
        }

    def search_nodes(self, moves, nodes, multipv=1):
        """Return (bestmove, candidates_list) where candidates = [{rank, move, stype, score, depth}]."""
        if self._multipv != multipv:
            self.send(f"setoption name MultiPV value {multipv}")
            self._multipv = multipv
        self.position(moves)
        self.send(f"go nodes {nodes}")

        latest_by_rank = {}

        def on_line(ln):
            if not ln.startswith("info ") or " score " not in ln or " pv " not in ln:
                return
            if " upperbound" in ln or " lowerbound" in ln:
                return
            ms = SCORE_RE.search(ln)
            mp = PV_RE.search(ln)
            if not ms or not mp:
                return
            mm = MULTIPV_RE.search(ln)
            md = DEPTH_RE.search(ln)
            rank = int(mm.group(1)) if mm else 1
            depth = int(md.group(1)) if md else 0
            latest_by_rank[rank] = {
                "rank": rank,
                "move": mp.group(1),
                "stype": ms.group(1),
                "score": int(ms.group(2)),
                "depth": depth,
            }

        best_line = self.until("bestmove ", on_line)
        best = best_line.split()[1]
        cands = [latest_by_rank[k] for k in sorted(latest_by_rank)]
        return best, cands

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


def pick_softmax_move(best, cands, legal, ply, rng, args):
    """Select a move using MultiPV + blunder/eval guardrails + decaying Softmax temperature."""
    valid = [c for c in cands if c["move"] in legal]
    if not valid:
        return best, {"move": best, "stype": "cp", "score": 0, "depth": 0}

    top = valid[0]
    # Outside opening phase, or mate, or position already beyond +/- max_abs_cp -> deterministic #1
    if ply >= args.softmax_plies or top["stype"] != "cp" or abs(top["score"]) > args.max_abs_cp:
        return top["move"], top

    top_cp = top["score"]
    eligible = [
        c for c in valid
        if c["stype"] == "cp"
        and c["score"] >= top_cp - args.max_drop_cp
        and abs(c["score"]) <= args.max_abs_cp
    ]
    if len(eligible) <= 1:
        return top["move"], top

    # Decaying temperature: higher early for broad opening tree, lower mid-opening for sharper lines
    temp = args.temp_early if ply < 8 else args.temp_late
    if temp <= 0:
        return top["move"], top

    weights = [math.exp((c["score"] - top_cp) / temp) for c in eligible]
    chosen = rng.choices(eligible, weights=weights, k=1)[0]
    return chosen["move"], chosen


def format_pgn_game(game, event):
    headers = [
        f'[Event "{event}"]',
        '[Site "VastAI"]',
        f'[White "{game["white"]}"]',
        f'[Black "{game["black"]}"]',
        f'[Result "{game["result"]}"]',
        f'[Termination "{game["reason"]}"]',
        f'[TimeControl "nodes={game["nodes_label"]}"]',
        '[Variant "Trapdoor"]',
        f'[Opening "{game["opening"]}"]',
        f'[Plies "{game["plies"]}"]',
    ]
    tokens = []
    ply_c = 0
    for i, mv in enumerate(game["moves"]):
        is_free = len(mv) == 5 and mv[:2] == mv[2:4]
        if ply_c % 2 == 0 and (i == 0 or not is_free):
            tokens.append(f"{ply_c // 2 + 1}.")
        tokens.append(mv)
        info = game["evals"].get(i)
        if info:
            if info["stype"] == "mate":
                sc = f"#{info['score']:+d}"
            else:
                sc = f"{info['score'] / 100.0:+.2f}"
            tokens.append(f"{{{sc} d={info['depth']}}}")
        if not is_free:
            ply_c += 1
    tokens.append(game["result"])

    lines = []
    cur = ""
    for tok in tokens:
        if cur and len(cur) + 1 + len(tok) > 92:
            lines.append(cur)
            cur = tok
        else:
            cur = f"{cur} {tok}" if cur else tok
    if cur:
        lines.append(cur)
    return "\n".join(headers) + "\n\n" + "\n".join(lines) + "\n\n"


def play_one_game(eng, seed_moves, rng, args, engine_label):
    eng.new_game()
    moves = list(seed_moves)
    plies = sum(1 for m in moves if not (len(m) == 5 and m[:2] == m[2:4]))
    evals = {}

    win_streak_w = 0
    win_streak_b = 0
    draw_streak = 0
    result = "1/2-1/2"
    reason = "limit"

    while True:
        st = eng.state(moves)
        if st["result"] != "*":
            result = st["result"]
            reason = st["reason"]
            break
        if plies >= args.max_plies:
            result = "1/2-1/2"
            reason = "limit"
            break

        in_opening = plies < args.softmax_plies
        mpv = min(args.multipv, len(st["legal"])) if in_opening else 1
        nodes = args.open_nodes if in_opening else args.main_nodes

        best, cands = eng.search_nodes(moves, nodes, multipv=mpv)
        chosen_mv, chosen_info = pick_softmax_move(best, cands, st["legal"], plies, rng, args)
        if chosen_mv not in st["legal"]:
            chosen_mv = best
        if chosen_mv not in st["legal"]:
            chosen_mv = next(iter(st["legal"]))

        idx = len(moves)
        evals[idx] = chosen_info
        moves.append(chosen_mv)

        # Track post-drop adjudication streaks (White-POV score)
        stm_white = (plies % 2 == 0)
        if chosen_info["stype"] == "mate":
            cp_stm = 20000 if chosen_info["score"] > 0 else -20000
        else:
            cp_stm = chosen_info["score"]
        cp_w = cp_stm if stm_white else -cp_stm

        is_free = len(chosen_mv) == 5 and chosen_mv[:2] == chosen_mv[2:4]
        if not is_free:
            plies += 1

        if st["left"] == 0 and plies >= 30:
            if cp_w >= args.adj_win_cp:
                win_streak_w += 1
                win_streak_b = 0
                draw_streak = 0
            elif cp_w <= -args.adj_win_cp:
                win_streak_b += 1
                win_streak_w = 0
                draw_streak = 0
            else:
                win_streak_w = 0
                win_streak_b = 0
                if plies >= args.adj_draw_min_ply and abs(cp_w) <= args.adj_draw_cp:
                    draw_streak += 1
                else:
                    draw_streak = 0

            if win_streak_w >= args.adj_win_plies:
                result = "1-0"
                reason = "adjudicated_win"
                break
            if win_streak_b >= args.adj_win_plies:
                result = "0-1"
                reason = "adjudicated_win"
                break
            if draw_streak >= args.adj_draw_plies:
                result = "1/2-1/2"
                reason = "adjudicated_draw"
                break

    return {
        "white": engine_label,
        "black": engine_label,
        "result": result,
        "reason": reason,
        "opening": " ".join(seed_moves),
        "plies": plies,
        "moves": moves,
        "evals": evals,
        "nodes_label": f"{args.open_nodes}/{args.main_nodes}",
    }


def load_seeds(seeds_file):
    if not seeds_file:
        return DEFAULT_SEEDS
    raw = json.loads(Path(seeds_file).read_text(encoding="utf-8"))
    out = []
    for entry in raw:
        if isinstance(entry, dict):
            mv = str(entry.get("moves", "")).strip()
            wt = float(entry.get("weight", 1.0))
        else:
            mv, wt = str(entry[0]).strip(), float(entry[1])
        if mv and wt > 0:
            out.append((mv, wt))
    if not out:
        raise ValueError(f"No valid seeds found in {seeds_file}")
    return out


def extract_interesting_seeds(db_path, out_seeds, top_n=40, min_games=12, target_plies=(4, 6, 8)):
    """Analyze trapdoor_games.db and extract the most interesting / high-performing lines for Phase 2."""
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute("SELECT moves, result FROM games").fetchall()
    conn.close()
    if not rows:
        print(f"No games found in {db_path}")
        return 1

    # Aggregate statistics for move prefixes at target_plies
    stats = {}
    for moves_str, res in rows:
        mvs = moves_str.split()
        for p in target_plies:
            if len(mvs) < p:
                continue
            prefix = " ".join(mvs[:p])
            st = stats.setdefault(prefix, [0, 0, 0])  # W, D, L
            if res == "1-0":
                st[0] += 1
            elif res == "1/2-1/2":
                st[1] += 1
            elif res == "0-1":
                st[2] += 1

    # Score lines: reward balanced decisive battles + strong lines that still have room to explore
    scored = []
    for prefix, (w, d, l) in stats.items():
        tot = w + d + l
        if tot < min_games:
            continue
        score_w = (w + 0.5 * d) / tot
        decisive = (w + l) / tot
        # Balance factor peaks near 0.50 (exciting double-edged lines) and still values sharp 0.35-0.65 lines
        balance = max(0.0, 1.0 - abs(score_w - 0.5) * 3.0)
        interest = balance * (0.4 + 0.6 * decisive) * math.log2(tot + 1)
        scored.append({
            "moves": prefix,
            "plies": len(prefix.split()),
            "games": tot,
            "w": w,
            "d": d,
            "l": l,
            "white_score": round(score_w * 100.0, 1),
            "decisive_pct": round(decisive * 100.0, 1),
            "weight": round(max(1.0, interest * 10.0), 2),
        })

    scored.sort(key=lambda x: x["weight"], reverse=True)
    # Deduplicate so we don't pick both a 4-ply line and its 6-ply child unless distinct
    picked = []
    for item in scored:
        if any(item["moves"].startswith(p["moves"] + " ") or p["moves"].startswith(item["moves"] + " ") for p in picked):
            continue
        picked.append(item)
        if len(picked) >= top_n:
            break

    out_path = Path(out_seeds)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(picked, indent=2) + "\n", encoding="utf-8")

    print(f"Extracted {len(picked)} interesting/balanced Trapdoor seeds from {len(rows):,} games -> {out_path}")
    print(f"{'#':>2}  {'Games':>5}  {'W%':>5}  {'Dec%':>5}  {'Wt':>5}  Line")
    for idx, item in enumerate(picked[:20], 1):
        print(
            f"{idx:2d}  {item['games']:5d}  {item['white_score']:5.1f}  "
            f"{item['decisive_pct']:5.1f}  {item['weight']:5.1f}  {item['moves']}"
        )
    return 0


def run_generation(args):
    engine_path = Path(args.engine).resolve()
    if not engine_path.exists():
        print(f"ERROR: engine binary not found: {engine_path}")
        return 1

    seeds = load_seeds(args.seeds_file)
    seed_moves_list = [s[0].split() for s in seeds]
    seed_weights = [s[1] for s in seeds]

    pgn_out = Path(args.pgn_out)
    pgn_out.parent.mkdir(parents=True, exist_ok=True)
    engine_label = engine_path.stem
    if args.before_net:
        engine_label += "+" + Path(args.before_net).stem

    stop_event = threading.Event()
    write_lock = threading.Lock()
    stats_lock = threading.Lock()
    done_cnt = [0]
    wdl = Counter()
    total_plies = [0]
    reasons = Counter()

    def handle_sig(signum, frame):
        if not stop_event.is_set():
            print("\nInterrupt received — finishing active games cleanly (flushed PGN preserved)...", flush=True)
            stop_event.set()

    signal.signal(signal.SIGINT, handle_sig)

    w = max(1, min(args.workers, args.games))
    base_n = args.games // w
    rem = args.games % w

    print(
        f"Generating {args.games:,} games with {w} workers | engine={engine_label} | "
        f"open={args.open_nodes:,}n (MPV={args.multipv}, drop<={args.max_drop_cp}cp, |ev|<={args.max_abs_cp}cp, "
        f"T={args.temp_early}->{args.temp_late}cp) | main={args.main_nodes:,}n | "
        f"seed_ratio={args.seed_ratio:.0%} ({len(seeds)} seeds) -> {pgn_out}",
        flush=True,
    )

    t0 = time.monotonic()
    pgn_fh = pgn_out.open("a" if args.append else "w", encoding="utf-8")

    def worker(wid, count):
        rng = random.Random(args.seed + wid * 1000003)
        eng = WorkerEngine(
            engine_path,
            hash_mb=args.hash,
            before_net=args.before_net,
            six_net=args.six_net,
        )
        try:
            for _ in range(count):
                if stop_event.is_set():
                    break
                if rng.random() < args.seed_ratio:
                    s_moves = rng.choices(seed_moves_list, weights=seed_weights, k=1)[0]
                else:
                    s_moves = []
                game = play_one_game(eng, s_moves, rng, args, engine_label)
                block = format_pgn_game(game, args.event)
                with write_lock:
                    pgn_fh.write(block)
                    pgn_fh.flush()
                with stats_lock:
                    done_cnt[0] += 1
                    wdl[game["result"]] += 1
                    total_plies[0] += game["plies"]
                    reasons[game["reason"]] += 1
        finally:
            eng.close()

    def reporter():
        while not stop_event.wait(5.0):
            with stats_lock:
                n = done_cnt[0]
                ww, dd, ll = wdl["1-0"], wdl["1/2-1/2"], wdl["0-1"]
                tp = total_plies[0]
            if n == 0:
                continue
            elapsed = max(0.001, time.monotonic() - t0)
            gpm = n / (elapsed / 60.0)
            eta_s = (args.games - n) / (n / elapsed) if n < args.games else 0
            print(
                f"[{elapsed:5.0f}s] {n:,}/{args.games:,} ({n*100/args.games:5.1f}%) | "
                f"{gpm:,.0f} g/min | W/D/L={ww*100/n:.1f}/{dd*100/n:.1f}/{ll*100/n:.1f}% | "
                f"avg_plies={tp/n:.1f} | ETA {eta_s:.0f}s",
                flush=True,
            )
            if n >= args.games:
                break

    rep_th = threading.Thread(target=reporter, daemon=True)
    rep_th.start()
    try:
        with ThreadPoolExecutor(max_workers=w) as pool:
            futs = [pool.submit(worker, i, base_n + (1 if i < rem else 0)) for i in range(w)]
            for f in futs:
                f.result()
    finally:
        stop_event.set()
        rep_th.join(timeout=2)
        pgn_fh.close()

    elapsed = max(0.001, time.monotonic() - t0)
    n = done_cnt[0]
    ww, dd, ll = wdl["1-0"], wdl["1/2-1/2"], wdl["0-1"]
    mb = pgn_out.stat().st_size / (1024 * 1024)
    print(
        f"\nDONE in {elapsed:.1f}s: {n:,} games ({n/(elapsed/60.0):,.0f} g/min) | "
        f"W/D/L={ww}/{dd}/{ll} ({ww*100/max(1,n):.1f}/{dd*100/max(1,n):.1f}/{ll*100/max(1,n):.1f}%) | "
        f"reasons={dict(reasons)} | {mb:.2f} MB in {pgn_out}",
        flush=True,
    )

    if args.import_db and n > 0:
        print(f"Importing {pgn_out} into {args.import_db}...", flush=True)
        rc = subprocess.call([
            sys.executable, str(HERE / "game_db.py"),
            "--db", str(args.import_db), "import", str(pgn_out),
        ])
        if rc != 0:
            print(f"WARNING: game_db.py import returned rc={rc}", flush=True)
            return rc
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--extract-seeds", type=Path, help="Extract top interesting/balanced opening seeds from a SQLite DB")
    parser.add_argument("--out-seeds", type=Path, default=Path("seeds_extracted.json"))
    parser.add_argument("--top", type=int, default=40, help="Number of seeds to extract")
    parser.add_argument("--min-games", type=int, default=12, help="Minimum games for a line to be extracted")

    parser.add_argument("--engine", type=Path, default=HERE.parent / "rr_bins" / ("v10_nnue.exe" if sys.platform == "win32" else "v10_nnue"))
    parser.add_argument("--before-net", type=Path, help="Optional BeforeNNUE .bin")
    parser.add_argument("--six-net", type=Path, help="Optional SixNNUE .bin")
    parser.add_argument("--workers", type=int, default=max(1, os.cpu_count() or 4))
    parser.add_argument("--games", type=int, default=5000)
    parser.add_argument("--hash", type=int, default=16, help="Hash MB per 1-thread worker")
    parser.add_argument("--open-nodes", type=int, default=120000, help="Nodes per move in opening softmax phase")
    parser.add_argument("--main-nodes", type=int, default=200000, help="Nodes per move from Move 11 onward")
    parser.add_argument("--multipv", type=int, default=5, help="MultiPV candidates in opening phase")
    parser.add_argument("--softmax-plies", type=int, default=20, help="Number of opening plies with softmax sampling (20 = Moves 1-10)")
    parser.add_argument("--max-drop-cp", type=int, default=60, help="Max cp below #1 move eligible for softmax")
    parser.add_argument("--max-abs-cp", type=int, default=200, help="Disable noisy sampling if |eval| exceeds this cp")
    parser.add_argument("--temp-early", type=float, default=40.0, help="Softmax temperature (cp) for plies 0-7 (Moves 1-4)")
    parser.add_argument("--temp-late", type=float, default=22.0, help="Softmax temperature (cp) for plies 8-19 (Moves 5-10)")
    parser.add_argument("--seed-ratio", type=float, default=0.5, help="Fraction of games starting from weighted opening seeds")
    parser.add_argument("--seeds-file", type=Path, help="Optional JSON seeds file from --extract-seeds")
    parser.add_argument("--adj-win-cp", type=int, default=400, help="Post-drop win adjudication threshold (cp)")
    parser.add_argument("--adj-win-plies", type=int, default=5, help="Consecutive plies >= adj-win-cp to adjudicate win")
    parser.add_argument("--adj-draw-cp", type=int, default=10, help="Post-drop draw adjudication threshold (cp)")
    parser.add_argument("--adj-draw-plies", type=int, default=10, help="Consecutive plies <= adj-draw-cp to adjudicate draw (10 = 5 full moves)")
    parser.add_argument("--adj-draw-min-ply", type=int, default=50, help="Minimum ply for draw adjudication (50 = move 25)")
    parser.add_argument("--max-plies", type=int, default=240)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--event", type=str, default="Trapdoor Quality DB")
    parser.add_argument("--pgn-out", type=Path, default=Path("quality_games.pgn"))
    parser.add_argument("--append", action="store_true", help="Append to --pgn-out instead of overwriting")
    parser.add_argument("--import-db", type=Path, help="Automatically import generated PGN into this SQLite DB")
    args = parser.parse_args()

    if args.extract_seeds:
        sys.exit(extract_interesting_seeds(args.extract_seeds, args.out_seeds, top_n=args.top, min_games=args.min_games))
    sys.exit(run_generation(args))


if __name__ == "__main__":
    main()
