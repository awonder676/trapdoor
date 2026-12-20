"""Generate a curated 20-line Trapdoor Chess opening book using top-theory lines within 30 cp of optimal."""
import argparse
import json
from pathlib import Path
import subprocess
import sys


class Prober:
    def __init__(self, binary, hash_mb=64):
        self.proc = subprocess.Popen(
            [str(binary)],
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
        self.send("setoption name Threads value 1")
        self.send(f"setoption name Hash value {hash_mb}")
        self.send("ucinewgame")
        self.send("isready")
        self.until("readyok")

    def send(self, cmd):
        self.proc.stdin.write(cmd + "\n")
        self.proc.stdin.flush()

    def until(self, prefix):
        for line in self.proc.stdout:
            s = line.strip()
            if s.startswith(prefix):
                return s
        raise RuntimeError(f"Engine exited waiting for {prefix}")

    def fen(self, moves):
        if moves:
            self.send("position startpos moves " + " ".join(moves))
        else:
            self.send("position startpos")
        self.send("trapstate")
        return self.until("trapstate\t").split("\t")[1]

    def multipv(self, moves, depth=12, k=8):
        self.send(f"setoption name MultiPV value {k}")
        if moves:
            self.send("position startpos moves " + " ".join(moves))
        else:
            self.send("position startpos")
        self.send(f"go depth {depth}")
        results = {}
        for line in self.proc.stdout:
            s = line.strip()
            if s.startswith(f"info depth {depth} ") and "multipv " in s and " pv " in s:
                parts = s.split()
                mp = int(parts[parts.index("multipv") + 1])
                sc_idx = parts.index("score")
                if parts[sc_idx + 1] != "cp":
                    continue
                cp = int(parts[sc_idx + 2])
                mv = parts[parts.index("pv") + 1]
                results[mp] = (mv, cp)
            if s.startswith("bestmove "):
                break
        return [results[i] for i in sorted(results)]

    def close(self):
        try:
            self.send("quit")
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()
            self.proc.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--depth", type=int, default=12)
    parser.add_argument("--margin", type=int, default=30, help="Max cp below best move")
    parser.add_argument("--target", type=int, default=20, help="Number of unique openings")
    args = parser.parse_args()

    prober = Prober(args.engine)
    try:
        print(f"Probing startpos at depth {args.depth}...", flush=True)
        ply1_all = prober.multipv([], depth=args.depth, k=8)
        best1 = ply1_all[0][1]
        ply1 = [(mv, cp) for mv, cp in ply1_all if best1 - cp <= args.margin]
        print(f"  1st moves within {args.margin}cp of best ({best1}cp): {ply1}", flush=True)

        book = []
        seen_fens = set()
        two_ply = []

        for m1, _ in ply1:
            replies = prober.multipv([m1], depth=args.depth, k=6)
            if not replies:
                continue
            best2 = replies[0][1]
            # Scores returned are from side-to-move (Black) perspective; negate for White eval
            good2 = [(mv, cp) for mv, cp in replies if best2 - cp <= args.margin]
            print(f"  After {m1}: within {args.margin}cp of best ({best2}cp): {good2}", flush=True)
            for m2, cp_b in good2:
                seq = [m1, m2]
                fen = prober.fen(seq)
                if fen in seen_fens:
                    continue
                seen_fens.add(fen)
                entry = {"moves": " ".join(seq), "eval_cp": -cp_b, "ply": 2, "fen": fen}
                book.append(entry)
                two_ply.append(entry)

        # Extend top 2-ply lines to 4-ply (moves within 30cp) until we reach target unique openings
        # Prefer well-balanced, classic Trapdoor openings
        preferred_roots = [
            "d2d4 e7e5",
            "d2d4 d7d5",
            "e2e4 e7e5",
            "e2e4 d7d5",
            "b1c3 e7e5",
            "g1f3 e7e5",
            "g1f3 d7d5",
            "d2d4 b8c6",
            "e2e4 b8c6",
        ]
        two_ply_map = {e["moves"]: e for e in two_ply}
        seeds = [two_ply_map[k] for k in preferred_roots if k in two_ply_map]
        for e in two_ply:
            if e not in seeds:
                seeds.append(e)

        print(f"Collected {len(book)} 2-ply lines; extending to {args.target} total...", flush=True)
        for seed in seeds:
            if len(book) >= args.target:
                break
            seq2 = seed["moves"].split()
            r3 = prober.multipv(seq2, depth=args.depth, k=4)
            if not r3:
                continue
            best3 = r3[0][1]
            good3 = [(mv, cp) for mv, cp in r3 if best3 - cp <= args.margin][:2]
            for m3, _ in good3:
                if len(book) >= args.target:
                    break
                seq3 = seq2 + [m3]
                r4 = prober.multipv(seq3, depth=args.depth, k=4)
                if not r4:
                    continue
                best4 = r4[0][1]
                good4 = [(mv, cp) for mv, cp in r4 if best4 - cp <= args.margin][:2]
                for m4, cp_b in good4:
                    if len(book) >= args.target:
                        break
                    seq4 = seq3 + [m4]
                    fen = prober.fen(seq4)
                    if fen in seen_fens:
                        continue
                    seen_fens.add(fen)
                    entry = {"moves": " ".join(seq4), "eval_cp": -cp_b, "ply": 4, "fen": fen}
                    book.append(entry)
                    print(f"  + {entry['moves']:22s}  eval={entry['eval_cp']:+4d}cp  (4-ply)", flush=True)

        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(book, indent=2) + "\n")
        print(f"\nWrote {len(book)} openings to {args.out}", flush=True)
        for i, e in enumerate(book, 1):
            print(f"  {i:2d}. {e['moves']:22s}  eval={e['eval_cp']:+4d}cp  ply={e['ply']}", flush=True)
    finally:
        prober.close()


if __name__ == "__main__":
    main()
