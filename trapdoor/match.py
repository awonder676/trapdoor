"""Play paired single-thread matches with fresh hash tables at equal nodes or time."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
from pathlib import Path
import platform
import random
import re
import statistics
from time import perf_counter_ns

import chess

from engine import BINARY, Engine

OPENINGS = [
    "", "e2e4 e7e5", "d2d4 d7d5", "c2c4 e7e5", "g1f3 g8f6",
    "e2e4 c7c5", "e2e4 e7e6", "e2e4 c7c6", "e2e4 d7d5", "e2e4 d7d6",
    "d2d4 g8f6", "d2d4 e7e6", "d2d4 d7d6", "d2d4 f7f5", "g1f3 d7d5",
    "b1c3 b8c6", "c2c4 c7c5", "e2e3 e7e6", "b2b3 e7e5", "g2g3 d7d5",
    "d2d4 d7d5 c2c4 e7e6", "e2e4 e7e5 g1f3 b8c6", "e2e4 e7e5 f2f4 e5f4",
    "e2e4 c7c5 g1f3 d7d6", "e2e4 e7e6 d2d4 d7d5", "d2d4 g8f6 c2c4 g7g6",
    "g1f3 g8f6 d2d4 d7d5", "e2e4 c7c6 d2d4 d7d5", "d2d4 d7d5 b1c3 g8f6",
    "c2c4 e7e5 b1c3 b8c6", "d2d4 d7d5 c1f4 c8f5", "e2e4 e7e5 f1c4 f8c5",
]


def opening_set(name):
    """Deterministic, disjoint suites of four-ply positions, excluding legacy lines."""
    if name == "legacy":
        return OPENINGS
    rng = random.Random(121624)
    seen = set()
    for line in OPENINGS:
        board = chess.Board()
        for token in line.split():
            board.push_uci(token)
        seen.add(board.board_fen())
    lines = []
    while len(lines) < 512:
        board = chess.Board()
        for _ in range(4):
            # Develop a minor piece or push an interior pawn. Keep the opening
            # equal in material and avoid destinations already under attack.
            choices = [m for m in board.legal_moves if not board.is_capture(m)
                       and board.piece_type_at(m.from_square) in (chess.PAWN, chess.KNIGHT, chess.BISHOP)
                       and 0 < chess.square_file(m.to_square) < 7
                       and chess.square_rank(m.from_square) in (0, 1, 6, 7)
                       and not board.is_attacked_by(not board.turn, m.to_square)]
            if not choices:
                break
            board.push(rng.choice(sorted(choices, key=str)))
        if board.ply() != 4 or board.board_fen() in seen or board.is_check():
            continue
        seen.add(board.board_fen())
        lines.append(" ".join(m.uci() for m in board.move_stack))
    start = 128 * ("dev", "confirm", "time", "deep").index(name)
    return lines[start:start+128]


def summary(games):
    """Use the opening pair as the sampling unit. Exclude unresolved pairs."""
    points = {"W": 1, "D": 0.5, "L": 0}
    pairs = []
    for a, b in zip(games[::2], games[1::2], strict=True):
        assert a["opening"] == b["opening"] and a["candidate"] == "white" and b["candidate"] == "black"
        if "limit" not in (a["reason"], b["reason"]):
            pairs.append((points[a["score"]] + points[b["score"]]) / 2)
    score = statistics.mean(pairs) if pairs else None
    margin = 1.96 * statistics.stdev(pairs) / math.sqrt(len(pairs)) if len(pairs) > 1 else None
    return dict(pairs=len(pairs), score=score, approx95_half_width=margin,
                reasons=Counter(g["reason"] for g in games),
                **{side: Counter(g["score"] for g in games
                                 if g["candidate"] == side and g["reason"] != "limit")
                   for side in ("white", "black")})


def game(args, opening, color, candidate=None, control=None, timeout=None, measure=False, select=None, setup=None):
    moves = opening.split()
    measurements = {"white": Counter(), "black": Counter()}
    options = dict(threads=getattr(args, "threads", 1), hash_mb=getattr(args, "hash_mb", 32),
                   timeout=timeout)
    with (Engine(args.candidate, weights=candidate, **options) as a,
          Engine(args.control, weights=control, **options) as b):
        if setup:
            setup(a, b)
        plies = sum(m[:2] != m[2:4] for m in moves)
        while True:
            engine = a if plies % 2 == color else b
            state = engine.state(None, moves)
            if state["result"] != "*" or plies >= 600:
                break
            nodes = args.nodes if engine == a else args.control_nodes or args.nodes
            limit = f"movetime {args.ms}" if args.ms else f"nodes {nodes}"
            if measure:
                lines = []
                start = perf_counter_ns()
                best = (select(engine, plies, state["legal"], limit, lines) if select
                        else engine.search(limit, callback=lines.append))
                totals = measurements[("white", "black")[plies % 2]]
                totals["elapsed_us"] += (perf_counter_ns() - start) // 1000
                totals["actions"] += 1
                for line in reversed(lines):
                    if m := re.search(r"\bnodes (\d+)\b", line):
                        totals["reported_nodes"] += int(m[1])
                        totals["reports"] += 1
                        break
            else:
                best = engine.search(limit)
            if best not in state["legal"]:
                raise ValueError((best, state, moves))
            moves.append(best)
            if best[:2] != best[2:4]:
                plies += 1
    result = state["result"]
    score = "D" if result in ("*", "1/2-1/2") else "W" if result == ("1-0", "0-1")[color] else "L"
    record = dict(opening=opening, candidate=("white", "black")[color], score=score,
                  reason=state["reason"] if result != "*" else "limit", moves=" ".join(moves))
    if measure:
        record["measurements"] = measurements
    return record


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("control", type=Path)
    parser.add_argument("--candidate", type=Path, default=BINARY)
    parser.add_argument("--nodes", type=int, default=50000)
    parser.add_argument("--control-nodes", type=int)
    parser.add_argument("--ms", type=int, help="Equal UCI movetime per action instead of nodes")
    parser.add_argument("--suite", choices=("legacy", "dev", "confirm", "time", "deep"), default="legacy")
    parser.add_argument("--pairs", type=int, default=16)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--log", type=Path)
    args = parser.parse_args()
    openings = opening_set(args.suite)
    if not 1 <= args.pairs <= len(openings):
        parser.error(f"Choose 1 to {len(openings)} pairs")
    if min(args.nodes, args.jobs, args.ms if args.ms is not None else 1,
           args.control_nodes if args.control_nodes is not None else 1) < 1:
        parser.error("Budgets and jobs must be positive")
    if args.ms and args.control_nodes:
        parser.error("Cannot mix time and node limits")
    with ThreadPoolExecutor(args.jobs) as pool:
        futures = [pool.submit(game, args, opening, side)
                   for opening in openings[:args.pairs] for side in (0, 1)]
        games, scores = [], Counter()
        for future in futures:
            row = future.result()
            games.append(row)
            scores[row["score"]] += 1
            print(len(games), row["candidate"], row["score"], row["reason"],
                  len(row["moves"].split()), dict(scores), flush=True)
        stats = summary(games)
        print(json.dumps(stats))
        if args.log:
            args.log.write_text(json.dumps(games, indent=2) + "\n")
            meta = dict(suite=args.suite, threads=1, hash_mb=32, jobs=args.jobs, ms=args.ms,
                        nodes=None if args.ms else args.nodes, control_nodes=args.control_nodes,
                        arch=platform.machine(), chess=chess.__version__, summary=stats)
            for key in ("candidate", "control"):
                binary = getattr(args, key)
                meta[key] = dict(name=binary.name, sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
            args.log.with_suffix(".meta.json").write_text(json.dumps(meta, indent=2) + "\n")
