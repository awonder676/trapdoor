"""Sharded Round-Robin Trapdoor tournament runner with --shard and --merge support.

Examples:
  # Run pairings 1-10 out of 15 on the fast PC:
  python trapdoor/round_robin.py --engines rr_bins/v0_stage1c.exe rr_bins/v1_corr_post.exe ... \
      --book trapdoor/trapdoor_book_20.json --tc 5+0.05 --jobs 12 --shard 1-10/15 --out results/shard_fastpc.json

  # Run pairings 11-15 out of 15 on the laptop:
  python trapdoor/round_robin.py --engines rr_bins/v0_stage1c.exe rr_bins/v1_corr_post.exe ... \
      --book trapdoor/trapdoor_book_20.json --tc 5+0.05 --jobs 8 --shard 11-15/15 --out results/shard_laptop.json

  # Merge shards into full cross-table + leaderboard:
  python trapdoor/round_robin.py --merge results/shard_fastpc.json results/shard_laptop.json --out results/rr_merged.json
"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import itertools
import json
import math
from pathlib import Path
import queue
import sys
from time import perf_counter

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from fast_match import (  # noqa: E402
    PersistentEngine,
    logistic_elo,
    parse_tc,
    pentanomial_stats,
    play_game,
)


def parse_shard(shard_str, total):
    if not shard_str:
        return 1, total
    left, denom = shard_str.split("/")
    if int(denom) != total:
        raise ValueError(f"Shard denominator {denom} does not match total pairings {total}")
    if "-" in left:
        a, b = map(int, left.split("-", 1))
    else:
        a = b = int(left)
    if not (1 <= a <= b <= total):
        raise ValueError(f"Invalid shard range {shard_str} for total={total}")
    return a, b


def run_pairing(eng_a_path, eng_b_path, openings, base_ms, inc_ms, jobs, hash_mb, overhead_ms):
    name_a = eng_a_path.stem
    name_b = eng_b_path.stem
    slot_queue = queue.Queue()
    slots = []
    for _ in range(min(jobs, len(openings))):
        pair = (
            PersistentEngine(eng_a_path, threads=1, hash_mb=hash_mb, overhead_ms=overhead_ms),
            PersistentEngine(eng_b_path, threads=1, hash_mb=hash_mb, overhead_ms=overhead_ms),
        )
        slots.append(pair)
        slot_queue.put(pair)

    t0 = perf_counter()
    wdl = Counter()
    reasons = Counter()
    penta = [0, 0, 0, 0, 0]
    totals = {
        "a": {"nodes": 0, "time_ms": 0.0, "search_ms": 0, "moves": 0},
        "b": {"nodes": 0, "time_ms": 0.0, "search_ms": 0, "moves": 0},
    }
    timeouts = 0
    games = []

    def play_pair(idx, opening):
        eng_a, eng_b = slot_queue.get()
        try:
            g0 = play_game(eng_a, eng_b, opening, 0, base_ms, inc_ms)
            g1 = play_game(eng_a, eng_b, opening, 1, base_ms, inc_ms)
            return idx, g0, g1
        finally:
            slot_queue.put((eng_a, eng_b))

    try:
        with ThreadPoolExecutor(max_workers=len(slots)) as pool:
            futs = [pool.submit(play_pair, i, op) for i, op in enumerate(openings)]
            for fut in as_completed(futs):
                _, g0, g1 = fut.result()
                pair_pts = g0["points"] + g1["points"]
                penta[int(round(pair_pts * 2))] += 1
                for g in (g0, g1):
                    games.append(g)
                    wdl[g["score"]] += 1
                    reasons[g["reason"]] += 1
                    if g["timeout"]:
                        timeouts += 1
                    for role_src, role_dst in (("cand", "a"), ("base", "b")):
                        for k in ("nodes", "time_ms", "search_ms", "moves"):
                            totals[role_dst][k] += g["stats"][role_src][k]
    finally:
        for eng_a, eng_b in slots:
            eng_a.close()
            eng_b.close()

    elapsed_s = perf_counter() - t0
    ps = pentanomial_stats(penta)
    nps_a = int(totals["a"]["nodes"] / max(0.001, totals["a"]["time_ms"] / 1000.0))
    nps_b = int(totals["b"]["nodes"] / max(0.001, totals["b"]["time_ms"] / 1000.0))

    print(
        f"  {name_a} vs {name_b}: "
        f"W/D/L={wdl['W']}/{wdl['D']}/{wdl['L']} "
        f"P={penta} Score={ps['score']*100:.1f}% "
        f"Elo={ps['elo']:+.1f}+/-{ps['elo_err']:.1f} "
        f"NPS={nps_a//1000}k/{nps_b//1000}k TO={timeouts} ({elapsed_s:.1f}s)",
        flush=True,
    )
    return {
        "a": name_a,
        "b": name_b,
        "wdl": {"W": wdl["W"], "D": wdl["D"], "L": wdl["L"]},
        "reasons": dict(reasons),
        "timeouts": timeouts,
        "elapsed_s": round(elapsed_s, 2),
        "stats": ps,
        "totals": totals,
        "nps": {"a": nps_a, "b": nps_b},
        "games": games,
    }


def build_tables(engines, pairings, baseline_name=None):
    if baseline_name is None:
        baseline_name = engines[0]
    matrix = {e: {o: None for o in engines} for e in engines}
    agg_penta = {e: [0, 0, 0, 0, 0] for e in engines}
    agg_wdl = {e: Counter() for e in engines}
    agg_nodes = {e: 0 for e in engines}
    agg_time_ms = {e: 0.0 for e in engines}
    agg_moves = {e: 0 for e in engines}
    h2h_base = {}

    for rec in pairings:
        a, b = rec["a"], rec["b"]
        wa, da, la = rec["wdl"]["W"], rec["wdl"]["D"], rec["wdl"]["L"]
        pa = rec["stats"]["pentanomial"]
        pb = list(reversed(pa))
        sa = rec["stats"]["score"]
        matrix[a][b] = {"score": sa, "elo": rec["stats"]["elo"], "wdl": (wa, da, la), "penta": pa}
        matrix[b][a] = {"score": 1.0 - sa, "elo": -rec["stats"]["elo"], "wdl": (la, da, wa), "penta": pb}

        for i in range(5):
            agg_penta[a][i] += pa[i]
            agg_penta[b][i] += pb[i]
        agg_wdl[a]["W"] += wa
        agg_wdl[a]["D"] += da
        agg_wdl[a]["L"] += la
        agg_wdl[b]["W"] += la
        agg_wdl[b]["D"] += da
        agg_wdl[b]["L"] += wa

        agg_nodes[a] += rec["totals"]["a"]["nodes"]
        agg_time_ms[a] += rec["totals"]["a"]["time_ms"]
        agg_moves[a] += rec["totals"]["a"]["moves"]
        agg_nodes[b] += rec["totals"]["b"]["nodes"]
        agg_time_ms[b] += rec["totals"]["b"]["time_ms"]
        agg_moves[b] += rec["totals"]["b"]["moves"]

        if a == baseline_name:
            h2h_base[b] = f"{-rec['stats']['elo']:+.1f} +/- {rec['stats']['elo_err']:.1f}"
        elif b == baseline_name:
            h2h_base[a] = f"{rec['stats']['elo']:+.1f} +/- {rec['stats']['elo_err']:.1f}"

    # Print Cross-Table
    print("\n=== CROSS-TABLE (row score% vs column) ===")
    col_w = max(14, max(len(e) for e in engines) + 2)
    header = " " * col_w + "".join(f"{e[:12]:>13s}" for e in engines)
    print(header)
    for r in engines:
        row_s = f"{r:<{col_w}s}"
        for c in engines:
            if r == c:
                row_s += f"{'---':>13s}"
            elif matrix[r][c] is None:
                row_s += f"{'(missing)':>13s}"
            else:
                m = matrix[r][c]
                row_s += f"{m['score']*100:5.1f}%({m['elo']:+4.0f})"
        print(row_s)

    # Print Leaderboard
    rows = []
    for e in engines:
        ps = pentanomial_stats(agg_penta[e])
        if not ps:
            continue
        avg_nps = int(agg_nodes[e] / max(0.001, agg_time_ms[e] / 1000.0))
        rows.append({
            "engine": e,
            "games": ps["games"],
            "wdl": dict(agg_wdl[e]),
            "pentanomial": agg_penta[e],
            "score": ps["score"],
            "elo_vs_field": ps["elo"],
            "elo_err": ps["elo_err"],
            "h2h_vs_base": h2h_base.get(e, "BASE" if e == baseline_name else "n/a"),
            "avg_nps": avg_nps,
        })
    rows.sort(key=lambda r: r["score"], reverse=True)

    print(f"\n=== LEADERBOARD (base={baseline_name}) ===")
    print(f"{'Rank':<5s} {'Engine':<18s} {'Games':>5s} {'W/D/L':>11s} {'Score%':>7s} {'Elo(Field)':>14s} {'H2H vs Base':>16s} {'Avg NPS':>10s}")
    for i, r in enumerate(rows, 1):
        wdl_s = f"{r['wdl'].get('W',0)}/{r['wdl'].get('D',0)}/{r['wdl'].get('L',0)}"
        print(
            f"{i:<5d} {r['engine']:<18s} {r['games']:>5d} {wdl_s:>11s} "
            f"{r['score']*100:>6.1f}% {r['elo_vs_field']:>+6.1f}+/-{r['elo_err']:<5.1f} "
            f"{r['h2h_vs_base']:>16s} {r['avg_nps']//1000:>8d}k"
        )
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--engines", nargs="+", type=Path)
    parser.add_argument("--book", type=Path)
    parser.add_argument("--tc", type=str, default="5+0.05")
    parser.add_argument("--pairs", type=int, help="Cap number of openings used from book")
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--hash", type=int, default=64)
    parser.add_argument("--overhead", type=int, default=50)
    parser.add_argument("--shard", type=str, help="1-indexed inclusive pairing range, e.g. 1-10/15")
    parser.add_argument("--merge", nargs="+", type=Path, help="Merge multiple shard JSON files")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    if args.merge:
        by_key = {}
        engines_order = []
        meta = {}
        for p in args.merge:
            data = json.loads(p.read_text())
            if not meta:
                meta = {k: data.get(k) for k in ("tc", "hash_mb", "book", "openings_count")}
            for e in data["engines"]:
                if e not in engines_order:
                    engines_order.append(e)
            for rec in data["pairings"]:
                key = tuple(sorted((rec["a"], rec["b"])))
                by_key[key] = rec
        pairings = list(by_key.values())
        expected = len(engines_order) * (len(engines_order) - 1) // 2
        print(f"Merged {len(args.merge)} shard(s): {len(pairings)}/{expected} pairings across {len(engines_order)} engines.")
        if len(pairings) < expected:
            print(f"WARNING: Missing {expected - len(pairings)} pairing(s)!")
        leaderboard = build_tables(engines_order, pairings)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        payload = {"meta": meta, "engines": engines_order, "leaderboard": leaderboard, "pairings": pairings}
        args.out.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"\nSaved merged results to {args.out}")
        return

    if not args.engines or not args.book:
        parser.error("--engines and --book are required unless using --merge")

    base_ms, inc_ms = parse_tc(args.tc)
    book_entries = json.loads(args.book.read_text())
    openings = [e["moves"] if isinstance(e, dict) else str(e) for e in book_entries]
    if args.pairs:
        openings = openings[: args.pairs]

    engine_paths = args.engines
    engine_names = [p.stem for p in engine_paths]
    all_pairs = list(itertools.combinations(range(len(engine_paths)), 2))
    total = len(all_pairs)
    lo, hi = parse_shard(args.shard, total)
    assigned = all_pairs[lo - 1 : hi]

    print(
        f"Round-Robin shard {lo}-{hi}/{total} ({len(assigned)} pairings x {len(openings)*2} games = "
        f"{len(assigned)*len(openings)*2} games) | TC={args.tc} | Hash={args.hash}MB | Jobs={args.jobs}",
        flush=True,
    )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    results = []
    t_all = perf_counter()
    for idx, (ia, ib) in enumerate(assigned, lo):
        print(f"\n[Pairing {idx}/{total}] {engine_names[ia]} vs {engine_names[ib]}", flush=True)
        rec = run_pairing(
            engine_paths[ia], engine_paths[ib], openings, base_ms, inc_ms, args.jobs, args.hash, args.overhead
        )
        results.append(rec)
        # Checkpoint after every pairing so nothing is lost if interrupted
        payload = {
            "tc": args.tc,
            "hash_mb": args.hash,
            "book": str(args.book.name),
            "openings_count": len(openings),
            "shard": f"{lo}-{hi}/{total}",
            "engines": engine_names,
            "elapsed_s": round(perf_counter() - t_all, 2),
            "pairings": results,
        }
        args.out.write_text(json.dumps(payload, indent=2) + "\n")

    print(f"\nShard complete in {perf_counter() - t_all:.1f}s. Saved to {args.out}")
    if len(results) == total:
        build_tables(engine_names, results)


if __name__ == "__main__":
    main()
