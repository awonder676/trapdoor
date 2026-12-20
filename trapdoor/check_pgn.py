"""Audit Trapdoor match / Round-Robin JSON reports and PGN anomalies.

Checks:
  1. Timeouts & time trouble (rem_ms < 500ms, single move > 30% of base time)
  2. Eval blunders & mate flips (when move_log is present)
  3. Pre-drop King falls (reason == 'drop') with per-engine breakdown & openings
  4. Game-length & termination anomalies (<= 24 plies, >= 600 plies, stalemate/rep)
  5. Search anomalies (depth <= 4 with > 2s remaining & > 1 legal move, nodes == 0, underpromotions)
  6. Color split (White vs Black W/D/L) per engine
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from fast_match import parse_tc, write_pgn  # noqa: E402


def _iter_games(data):
    """Normalize both fast_match.py and round_robin.py JSON payloads into uniform game dicts."""
    out = []
    if "pairings" in data:
        # round_robin.py format (single shard or merged)
        tc = data.get("tc") or data.get("meta", {}).get("tc", "5+0.05")
        for p in data["pairings"]:
            a, b = p["a"], p["b"]
            for g in p.get("games", []):
                gg = dict(g)
                gg.setdefault("cand_name", a)
                gg.setdefault("base_name", b)
                gg.setdefault("tc", tc)
                out.append(gg)
    elif "games" in data:
        s = data.get("summary", {})
        cand = Path(s.get("candidate", {}).get("name", "cand")).stem
        base = Path(s.get("baseline", {}).get("name", "base")).stem
        tc = s.get("tc", "10+0.1")
        for g in data["games"]:
            gg = dict(g)
            gg.setdefault("cand_name", cand)
            gg.setdefault("base_name", base)
            gg.setdefault("tc", tc)
            out.append(gg)
    else:
        raise ValueError("Unrecognized JSON format (expected 'games' or 'pairings').")
    return out


def _sides(g):
    if g["cand_color"] == "white":
        return g["cand_name"], g["base_name"]
    return g["base_name"], g["cand_name"]


def _winner_loser(g):
    w, b = _sides(g)
    if g["result"] == "1-0":
        return w, b
    if g["result"] == "0-1":
        return b, w
    return None, None


def audit_games(games, engine_filter=None):
    if engine_filter:
        games = [g for g in games if engine_filter in (g["cand_name"], g["base_name"])]

    print(f"=== AUDIT: {len(games)} games ===" + (f" (filter={engine_filter})" if engine_filter else ""))
    if not games:
        return

    reasons = Counter(g["reason"] for g in games)
    print(f"Terminations: {dict(reasons)}")

    # Per-engine color & termination stats
    eng_color = defaultdict(lambda: {"W": Counter(), "B": Counter()})
    drop_losses = defaultdict(list)
    short_games = []
    limit_games = []
    timeouts = []
    low_clock = []
    slow_moves = []
    blunders = []
    mate_flips = []
    low_depth = []
    zero_nodes = []
    underpromos = []
    has_log = 0

    for gi, g in enumerate(games):
        w, b = _sides(g)
        win, lose = _winner_loser(g)
        if g["result"] == "1-0":
            eng_color[w]["W"]["W"] += 1
            eng_color[b]["B"]["L"] += 1
        elif g["result"] == "0-1":
            eng_color[w]["W"]["L"] += 1
            eng_color[b]["B"]["W"] += 1
        else:
            eng_color[w]["W"]["D"] += 1
            eng_color[b]["B"]["D"] += 1

        if g.get("timeout"):
            timeouts.append((gi, g))
        if g.get("reason") == "drop" and lose:
            drop_losses[lose].append((gi, g, win))
        if g.get("plies", 0) <= 24:
            short_games.append((gi, g))
        if g.get("reason") == "limit" or g.get("plies", 0) >= 600:
            limit_games.append((gi, g))

        mv_list = g.get("moves", "").split()
        for mv in mv_list:
            if len(mv) == 5 and mv[:2] == mv[2:4] and mv[4].lower() in ("r", "b", "n"):
                underpromos.append((gi, g, mv))

        log = g.get("move_log")
        if not log:
            continue
        has_log += 1
        base_ms, _ = parse_tc(g.get("tc", "10+0.1"))
        prev_eval = {"W": None, "B": None}

        for entry in log:
            side = entry["side"]
            eng_name = w if side == "W" else b
            rem = entry.get("rem_ms", 999999)
            ms = entry.get("ms", 0)
            depth = entry.get("depth", 0)
            stype = entry.get("stype", "")
            score = entry.get("score", 0)
            nodes = entry.get("nodes", 0)
            legal_n = entry.get("legal_n", 99)

            if rem < 500:
                low_clock.append((gi, eng_name, entry))
            if base_ms > 0 and ms > 0.30 * base_ms:
                slow_moves.append((gi, eng_name, base_ms, entry))
            if nodes == 0 and legal_n > 1:
                zero_nodes.append((gi, eng_name, entry))
            if depth <= 4 and rem > 2000 and legal_n > 1 and stype != "mate" and abs(score) < 10000:
                low_depth.append((gi, eng_name, entry))

            if stype == "cp" and prev_eval[side] is not None:
                ps, pv = prev_eval[side]
                if ps == "cp" and pv - score >= 300:
                    blunders.append((gi, eng_name, pv, score, entry))
            if stype == "mate" and prev_eval[side] is not None:
                ps, pv = prev_eval[side]
                if ps == "mate" and pv > 0 and score < 0:
                    mate_flips.append((gi, eng_name, pv, score, entry))
            if stype:
                prev_eval[side] = (stype, score)

    # 1. Color split
    print("\n--- Per-Engine Color Split (W/D/L) ---")
    for eng in sorted(eng_color):
        ww = eng_color[eng]["W"]
        bb = eng_color[eng]["B"]
        wt = ww["W"] + ww["D"] + ww["L"]
        bt = bb["W"] + bb["D"] + bb["L"]
        ws = (ww["W"] + 0.5 * ww["D"]) / max(1, wt) * 100
        bs = (bb["W"] + 0.5 * bb["D"]) / max(1, bt) * 100
        print(
            f"  {eng:<16s} | White: {ww['W']:2d}/{ww['D']:2d}/{ww['L']:2d} ({ws:4.1f}%) "
            f"| Black: {bb['W']:2d}/{bb['D']:2d}/{bb['L']:2d} ({bs:4.1f}%)"
        )

    # 2. Pre-drop King falls
    total_drops = sum(len(v) for v in drop_losses.values())
    print(f"\n--- Pre-Drop King Falls: {total_drops} total ---")
    for eng, lst in sorted(drop_losses.items(), key=lambda kv: -len(kv[1])):
        print(f"  {eng:<16s}: {len(lst)} loss(es) by drop")
    if total_drops:
        for eng, lst in sorted(drop_losses.items(), key=lambda kv: -len(kv[1])):
            for gi, g, win in lst[:5]:
                short_mvs = " ".join(g.get("moves", "").split()[:20])
                print(f"    [game {gi}] {eng} fell vs {win} ({g['cand_color']} cand) opening='{g['opening']}' -> {short_mvs}")
            if len(lst) > 5:
                print(f"    ... ({len(lst) - 5} more for {eng})")

    # 3. Timeouts & time trouble
    print(f"\n--- Timeouts & Time Trouble ---")
    print(f"  Timeouts: {len(timeouts)}")
    for gi, g in timeouts[:10]:
        w, b = _sides(g)
        print(f"    [game {gi}] {w} vs {b} result={g['result']} ply={g['plies']} opening='{g['opening']}'")
    if has_log:
        print(f"  Moves with rem_ms < 500ms: {len(low_clock)}")
        for gi, eng, e in low_clock[:5]:
            print(f"    [game {gi}] {eng} ply={e['ply']} mv={e['move']} ms={e['ms']} rem={e['rem_ms']}ms")
        print(f"  Single moves > 30% of base TC: {len(slow_moves)}")
        for gi, eng, bms, e in slow_moves[:5]:
            print(f"    [game {gi}] {eng} ply={e['ply']} mv={e['move']} ms={e['ms']} (base={bms}ms)")
    else:
        print("  (No per-move move_log in this JSON — clock/eval/depth checks skipped)")

    # 4. Game-length anomalies
    print(f"\n--- Game-Length & Underpromotion Anomalies ---")
    print(f"  Short games (<= 24 plies): {len(short_games)}")
    print(f"  Move-limit draws (>= 600 plies): {len(limit_games)}")
    print(f"  Underpromotions (r/b/n): {len(underpromos)}")
    for gi, g, mv in underpromos[:10]:
        w, b = _sides(g)
        print(f"    [game {gi}] {w} vs {b} underpromo={mv} result={g['result']}")

    # 5. Eval & search anomalies (only when move_log exists)
    if has_log:
        print(f"\n--- Search & Eval Anomalies ({has_log}/{len(games)} games with move_log) ---")
        print(f"  Eval drops >= 300cp (same side consecutive): {len(blunders)}")
        for gi, eng, pv, sc, e in blunders[:10]:
            print(f"    [game {gi}] {eng} ply={e['ply']} left={e['left']} mv={e['move']} {pv:+d} -> {sc:+d}cp (d={e['depth']})")
        print(f"  Mate flips (+M to -M): {len(mate_flips)}")
        for gi, eng, pv, sc, e in mate_flips[:10]:
            print(f"    [game {gi}] {eng} ply={e['ply']} left={e['left']} mv={e['move']} #{pv:+d} -> #{sc:+d} (d={e['depth']})")
        print(f"  Low-depth anomalies (d<=4, rem>2s, legal>1): {len(low_depth)}")
        for gi, eng, e in low_depth[:10]:
            print(f"    [game {gi}] {eng} ply={e['ply']} left={e['left']} mv={e['move']} d={e['depth']} rem={e['rem_ms']}ms")
        print(f"  Zero-node moves (legal>1): {len(zero_nodes)}")
        for gi, eng, e in zero_nodes[:10]:
            print(f"    [game {gi}] {eng} ply={e['ply']} mv={e['move']} d={e['depth']} nodes=0")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inputs", nargs="+", type=Path, help="Match or Round-Robin JSON file(s)")
    parser.add_argument("--engine", type=str, help="Filter audit to games involving this engine name")
    parser.add_argument("--export-pgn", type=Path, help="Optionally export loaded games to a PGN file")
    args = parser.parse_args()

    all_games = []
    for p in args.inputs:
        data = json.loads(p.read_text(encoding="utf-8"))
        all_games.extend(_iter_games(data))

    audit_games(all_games, engine_filter=args.engine)

    if args.export_pgn and all_games:
        g0 = all_games[0]
        write_pgn(all_games, args.export_pgn, g0["cand_name"], g0["base_name"], g0.get("tc", "10+0.1"))
        print(f"\nExported {len(all_games)} games to PGN: {args.export_pgn}")


if __name__ == "__main__":
    main()
