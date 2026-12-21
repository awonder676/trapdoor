"""SQLite PGN/JSON game database with Trapdoor transposition-aware Opening Explorer.

Canonical position key:
    "{placement_norm} {turn} {castling_rights} {ep_square} {plies_to_drop}"

Before the drop (plies_to_drop > 0), move orders reaching the exact same board,
turn, castling rights, legal en-passant square, and remaining plies merge into
one node (transpositions combine automatically). After the drop (plies_to_drop == 0),
all 6x6 transpositions merge as well.

Usage:
    python trapdoor/game_db.py --db results/trapdoor_games.db import results/rr_merged_600g.json ...
    python trapdoor/game_db.py --db results/trapdoor_games.db stats
    python trapdoor/game_db.py --db results/trapdoor_games.db query --moves "d2d4 d7d5 e2e4"
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys

HERE = Path(__file__).resolve().parent
DEPS = HERE.parent / "dependencies"
if DEPS.exists() and str(DEPS) not in sys.path:
    sys.path.insert(0, str(DEPS))

import chess  # noqa: E402

TRAPDOOR_PLY = 24
RIM_BB = chess.BB_FILE_A | chess.BB_FILE_H | chess.BB_RANK_1 | chess.BB_RANK_8
MOVE_RE = re.compile(r"^[a-h][1-8][a-h][1-8][qrbn]?$")
HEADER_RE = re.compile(r'^\[(\w+)\s+"(.*)"\]$')
COMMENT_EVAL_RE = re.compile(r"([+-]\d+\.\d+|#[+-]?\d+)")
PROMO_MAP = {"q": chess.QUEEN, "r": chess.ROOK, "b": chess.BISHOP, "n": chess.KNIGHT}
PIECE_LETTER = {
    chess.PAWN: "",
    chess.KNIGHT: "N",
    chess.BISHOP: "B",
    chess.ROOK: "R",
    chess.QUEEN: "Q",
    chess.KING: "K",
}


def canonical_pos_key(fen, left):
    parts = fen.split()
    placement, turn, rights, ep = parts[0], parts[1], parts[2], parts[3]
    if "*" in placement:
        placement = re.sub(
            r"[1-8]+", lambda m: str(sum(map(int, m[0]))), placement.replace("*", "1")
        )
    if left <= 0:
        rights = "-"
        ep = "-"
        left = 0
    return f"{placement} {turn} {rights} {ep} {left}"


def _format_post_drop_san(board, mv):
    if len(mv) == 5 and mv[:2] == mv[2:4]:
        return f"{mv[:2]}={mv[4].upper()}"
    from_sq = chess.parse_square(mv[:2])
    to_sq = chess.parse_square(mv[2:4])
    piece = board.piece_at(from_sq)
    if piece is None:
        return mv
    capture = board.piece_at(to_sq) is not None
    promo = f"={mv[4].upper()}" if len(mv) == 5 else ""
    if piece.piece_type == chess.PAWN:
        prefix = f"{mv[0]}x" if capture else ""
        return f"{prefix}{mv[2:4]}{promo}"
    return f"{PIECE_LETTER[piece.piece_type]}{'x' if capture else ''}{mv[2:4]}{promo}"


def replay_game_for_index(moves, evals_by_idx=None):
    """Replay a Trapdoor UCI move list yielding (pos_key, move_uci, san, ply, eval_w_cp)."""
    board = chess.Board()
    plies = 0
    records = []
    for i, mv in enumerate(moves):
        if not MOVE_RE.fullmatch(mv):
            raise ValueError(f"Invalid UCI move {mv!r} at action {i}")
        left = max(0, TRAPDOOR_PLY - plies)
        fen = board.fen(en_passant="legal") if left > 0 else board.fen(en_passant="fen")
        pos_key = canonical_pos_key(fen, left)
        is_free_promo = len(mv) == 5 and mv[:2] == mv[2:4]

        if is_free_promo:
            san = f"{mv[:2]}={mv[4].upper()}"
        elif left > 0:
            cm = chess.Move.from_uci(mv)
            if cm in board.legal_moves:
                san = board.san(cm)
            else:
                san = _format_post_drop_san(board, mv)
        else:
            san = _format_post_drop_san(board, mv)

        eval_w = None
        if evals_by_idx and i in evals_by_idx:
            eval_w = evals_by_idx[i]

        records.append((pos_key, mv, san, plies, eval_w))

        from_sq = chess.parse_square(mv[:2])
        to_sq = chess.parse_square(mv[2:4])
        if is_free_promo:
            board.set_piece_at(from_sq, chess.Piece(PROMO_MAP[mv[4]], board.turn))
            # Free promotion keeps the same side to move and does not advance ply
            continue

        if left > 0:
            cm = chess.Move.from_uci(mv)
            board.push(cm)
            plies += 1
            if plies == TRAPDOOR_PLY:
                for sq in chess.SquareSet(RIM_BB):
                    board.remove_piece_at(sq)
                board.castling_rights = 0
                board.ep_square = None
        else:
            piece = board.remove_piece_at(from_sq)
            if piece is None:
                raise ValueError(f"Missing piece on {mv[:2]} at post-drop ply {plies}")
            if len(mv) == 5:
                piece = chess.Piece(PROMO_MAP[mv[4]], piece.color)
            board.set_piece_at(to_sq, piece)
            board.turn = not board.turn
            board.ep_square = None
            board.castling_rights = 0
            plies += 1

    return records


def init_db(db_path):
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS games (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_hash TEXT UNIQUE NOT NULL,
            white TEXT NOT NULL,
            black TEXT NOT NULL,
            result TEXT NOT NULL,
            reason TEXT NOT NULL,
            tc TEXT NOT NULL,
            event TEXT NOT NULL,
            opening TEXT NOT NULL,
            plies INTEGER NOT NULL,
            moves TEXT NOT NULL,
            source TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS pos_moves (
            pos_key TEXT NOT NULL,
            move_uci TEXT NOT NULL,
            san TEXT NOT NULL,
            w INTEGER NOT NULL DEFAULT 0,
            d INTEGER NOT NULL DEFAULT 0,
            l INTEGER NOT NULL DEFAULT 0,
            total INTEGER NOT NULL DEFAULT 0,
            eval_sum REAL NOT NULL DEFAULT 0.0,
            eval_cnt INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (pos_key, move_uci)
        );

        CREATE TABLE IF NOT EXISTS pos_games (
            pos_key TEXT NOT NULL,
            game_id INTEGER NOT NULL,
            ply INTEGER NOT NULL,
            move_uci TEXT NOT NULL,
            PRIMARY KEY (pos_key, game_id, ply)
        );

        CREATE INDEX IF NOT EXISTS idx_pos_games_key ON pos_games(pos_key);
        CREATE INDEX IF NOT EXISTS idx_pos_games_game ON pos_games(game_id);
        """
    )
    conn.commit()
    return conn


def _evals_from_move_log(opening_len, move_log):
    evals = {}
    if not move_log:
        return evals
    for idx_m, entry in enumerate(move_log):
        stype = entry.get("stype", "")
        if stype == "cp":
            sc = float(entry.get("score", 0))
        elif stype == "mate":
            sc = 1000.0 if entry.get("score", 0) > 0 else -1000.0
        else:
            continue
        wsc = sc if entry.get("side") == "W" else -sc
        evals[opening_len + idx_m] = wsc
    return evals


def _insert_game(conn, rec):
    white = rec["white"]
    black = rec["black"]
    result = rec["result"]
    moves_str = rec["moves"].strip()
    moves = moves_str.split()
    game_hash = hashlib.sha256(f"{white}|{black}|{result}|{moves_str}".encode("utf-8")).hexdigest()

    cur = conn.execute("SELECT 1 FROM games WHERE game_hash = ?", (game_hash,))
    if cur.fetchone():
        return False

    records = replay_game_for_index(moves, rec.get("evals_by_idx"))
    cur = conn.execute(
        """
        INSERT INTO games (game_hash, white, black, result, reason, tc, event, opening, plies, moves, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            game_hash,
            white,
            black,
            result,
            rec.get("reason", ""),
            rec.get("tc", ""),
            rec.get("event", ""),
            rec.get("opening", ""),
            int(rec.get("plies", 0)),
            moves_str,
            rec.get("source", ""),
        ),
    )
    game_id = cur.lastrowid

    dw = 1 if result == "1-0" else 0
    dd = 1 if result == "1/2-1/2" else 0
    dl = 1 if result == "0-1" else 0

    for pos_key, mv, san, ply, eval_w in records:
        es = float(eval_w) if eval_w is not None else 0.0
        ec = 1 if eval_w is not None else 0
        conn.execute(
            """
            INSERT INTO pos_moves (pos_key, move_uci, san, w, d, l, total, eval_sum, eval_cnt)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(pos_key, move_uci) DO UPDATE SET
                w = w + excluded.w,
                d = d + excluded.d,
                l = l + excluded.l,
                total = total + 1,
                eval_sum = eval_sum + excluded.eval_sum,
                eval_cnt = eval_cnt + excluded.eval_cnt
            """,
            (pos_key, mv, san, dw, dd, dl, es, ec),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO pos_games (pos_key, game_id, ply, move_uci)
            VALUES (?, ?, ?, ?)
            """,
            (pos_key, game_id, ply, mv),
        )
    return True


def _parse_pgn_games(path):
    text = Path(path).read_text(encoding="utf-8")
    games = []
    headers = {}
    body_lines = []

    def flush():
        if not headers or not body_lines:
            return
        body = " ".join(body_lines)
        # Tokenize UCI moves and optional {...} comments
        tokens = re.findall(r"\{[^}]*\}|\S+", body)
        moves = []
        evals = {}
        ply_est = 0
        for tok in tokens:
            if tok.startswith("{"):
                m = COMMENT_EVAL_RE.search(tok)
                if m and moves:
                    raw = m.group(1)
                    if raw.startswith("#"):
                        val = 1000.0 if int(raw[1:]) >= 0 else -1000.0
                    else:
                        val = float(raw) * 100.0
                    is_white_move = (ply_est % 2 == 1) if not (len(moves[-1]) == 5 and moves[-1][:2] == moves[-1][2:4]) else (ply_est % 2 == 0)
                    evals[len(moves) - 1] = val if is_white_move else -val
                continue
            if re.match(r"^\d+\.+$", tok) or tok in ("1-0", "0-1", "1/2-1/2", "*"):
                continue
            if MOVE_RE.fullmatch(tok):
                moves.append(tok)
                if not (len(tok) == 5 and tok[:2] == tok[2:4]):
                    ply_est += 1
        if moves:
            games.append(
                {
                    "white": headers.get("White", "White"),
                    "black": headers.get("Black", "Black"),
                    "result": headers.get("Result", "*"),
                    "reason": headers.get("Termination", ""),
                    "tc": headers.get("TimeControl", ""),
                    "event": headers.get("Event", ""),
                    "opening": headers.get("Opening", ""),
                    "plies": int(headers.get("Plies", ply_est) or ply_est),
                    "moves": " ".join(moves),
                    "source": Path(path).name,
                    "evals_by_idx": evals,
                }
            )

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            if headers and body_lines:
                flush()
                headers = {}
                body_lines = []
            continue
        hm = HEADER_RE.match(line)
        if hm and not body_lines:
            headers[hm.group(1)] = hm.group(2)
        else:
            body_lines.append(line)
    flush()
    return games


def _parse_json_games(path):
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    if "pairings" in data:
        tc = data.get("tc") or data.get("meta", {}).get("tc", "")
        event = f"Round-Robin ({tc})" if tc else "Round-Robin"
        for p in data["pairings"]:
            a, b = p["a"], p["b"]
            for g in p.get("games", []):
                w = a if g["cand_color"] == "white" else b
                bl = b if g["cand_color"] == "white" else a
                opening = g.get("opening", "")
                out.append(
                    {
                        "white": w,
                        "black": bl,
                        "result": g["result"],
                        "reason": g.get("reason", ""),
                        "tc": tc,
                        "event": event,
                        "opening": opening,
                        "plies": g.get("plies", 0),
                        "moves": g["moves"],
                        "source": path.name,
                        "evals_by_idx": _evals_from_move_log(len(opening.split()), g.get("move_log")),
                    }
                )
    elif "games" in data:
        s = data.get("summary", {})
        cand = Path(s.get("candidate", {}).get("name", "cand")).stem
        base = Path(s.get("baseline", {}).get("name", "base")).stem
        tc = s.get("tc", "")
        suite = s.get("book") or s.get("suite") or ""
        event = f"Match {cand} vs {base}" + (f" ({suite})" if suite else "")
        for g in data["games"]:
            w = cand if g["cand_color"] == "white" else base
            bl = base if g["cand_color"] == "white" else cand
            opening = g.get("opening", "")
            out.append(
                {
                    "white": w,
                    "black": bl,
                    "result": g["result"],
                    "reason": g.get("reason", ""),
                    "tc": tc,
                    "event": event,
                    "opening": opening,
                    "plies": g.get("plies", 0),
                    "moves": g["moves"],
                    "source": path.name,
                    "evals_by_idx": _evals_from_move_log(len(opening.split()), g.get("move_log")),
                }
            )
    else:
        raise ValueError(f"Unrecognized JSON format in {path}")
    return out


def import_file(conn, path):
    path = Path(path)
    if path.suffix.lower() == ".pgn":
        games = _parse_pgn_games(path)
    else:
        games = _parse_json_games(path)
    added = 0
    skipped = 0
    with conn:
        for rec in games:
            if _insert_game(conn, rec):
                added += 1
            else:
                skipped += 1
    return added, skipped


def query_position(conn, fen, left, limit_games=12):
    pos_key = canonical_pos_key(fen, left)
    db_games = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
    rows = conn.execute(
        """
        SELECT move_uci, san, w, d, l, total, eval_sum, eval_cnt
        FROM pos_moves
        WHERE pos_key = ?
        ORDER BY total DESC, w DESC, move_uci ASC
        """,
        (pos_key,),
    ).fetchall()

    total = sum(r[5] for r in rows)
    tw = sum(r[2] for r in rows)
    td = sum(r[3] for r in rows)
    tl = sum(r[4] for r in rows)
    moves = []
    for mv, san, w, d, l, cnt, es, ec in rows:
        avg_eval = round((es / ec) / 100.0, 2) if ec else None
        moves.append(
            {
                "uci": mv,
                "san": san,
                "total": cnt,
                "w": w,
                "d": d,
                "l": l,
                "w_pct": round(w * 100.0 / cnt, 1),
                "d_pct": round(d * 100.0 / cnt, 1),
                "l_pct": round(l * 100.0 / cnt, 1),
                "score_pct": round((w + 0.5 * d) * 100.0 / cnt, 1),
                "avg_eval": avg_eval,
            }
        )

    # Count distinct move-order prefixes reaching this exact position (transpositions)
    game_rows = conn.execute(
        """
        SELECT g.id, g.white, g.black, g.result, g.reason, g.tc, g.plies, g.moves, pg.ply, pg.move_uci
        FROM pos_games pg
        JOIN games g ON g.id = pg.game_id
        WHERE pg.pos_key = ?
        ORDER BY (CASE WHEN g.tc = '10+0.1' THEN 0 ELSE 1 END), g.id DESC
        """,
        (pos_key,),
    ).fetchall()

    distinct_prefixes = set()
    sample_games = []
    for gid, white, black, result, reason, tc, plies, moves_str, ply, next_mv in game_rows:
        mv_tokens = moves_str.split()
        # Count non-free-promo plies up to ply for prefix comparison
        pref = []
        p = 0
        for tok in mv_tokens:
            if p >= ply:
                break
            pref.append(tok)
            if not (len(tok) == 5 and tok[:2] == tok[2:4]):
                p += 1
        distinct_prefixes.add(" ".join(pref))
        if len(sample_games) < limit_games:
            sample_games.append(
                {
                    "id": gid,
                    "white": white,
                    "black": black,
                    "result": result,
                    "reason": reason,
                    "tc": tc,
                    "plies": plies,
                    "ply": ply,
                    "move_uci": next_mv,
                    "moves": moves_str,
                }
            )

    return {
        "pos_key": pos_key,
        "db_games": db_games,
        "total": total,
        "w": tw,
        "d": td,
        "l": tl,
        "transpositions": len(distinct_prefixes),
        "moves": moves,
        "games": sample_games,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=HERE.parent / "results" / "trapdoor_games.db")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_imp = sub.add_parser("import", help="Import JSON or PGN files into the database")
    p_imp.add_argument("files", nargs="+", type=Path)

    sub.add_parser("stats", help="Show database summary statistics")

    p_q = sub.add_parser("query", help="Query opening explorer stats for a move sequence")
    p_q.add_argument("--moves", type=str, default="")

    args = parser.parse_args()
    conn = init_db(args.db)
    try:
        if args.cmd == "import":
            tot_add = tot_skip = 0
            for f in args.files:
                added, skipped = import_file(conn, f)
                tot_add += added
                tot_skip += skipped
                print(f"Imported {f.name}: +{added} added, {skipped} duplicates skipped")
            total_games = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
            total_pos = conn.execute("SELECT COUNT(DISTINCT pos_key) FROM pos_moves").fetchone()[0]
            print(f"DB totals ({args.db}): {total_games} games, {total_pos} unique positions (+{tot_add}, {tot_skip} skipped)")
        elif args.cmd == "stats":
            total_games = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
            total_pos = conn.execute("SELECT COUNT(DISTINCT pos_key) FROM pos_moves").fetchone()[0]
            total_edges = conn.execute("SELECT COUNT(*) FROM pos_moves").fetchone()[0]
            total_links = conn.execute("SELECT COUNT(*) FROM pos_games").fetchone()[0]
            by_res = dict(conn.execute("SELECT result, COUNT(*) FROM games GROUP BY result").fetchall())
            by_src = conn.execute("SELECT source, COUNT(*) FROM games GROUP BY source ORDER BY COUNT(*) DESC").fetchall()
            print(f"DB: {args.db}")
            print(f"  Games: {total_games} | Results: {by_res}")
            print(f"  Unique positions: {total_pos} | Move edges: {total_edges} | Game links: {total_links}")
            print("  Sources:")
            for src, cnt in by_src:
                print(f"    {src}: {cnt}")
        elif args.cmd == "query":
            board = chess.Board()
            plies = 0
            for mv in args.moves.split():
                if len(mv) == 5 and mv[:2] == mv[2:4]:
                    board.set_piece_at(chess.parse_square(mv[:2]), chess.Piece(PROMO_MAP[mv[4]], board.turn))
                    continue
                left = max(0, TRAPDOOR_PLY - plies)
                if left > 0:
                    board.push(chess.Move.from_uci(mv))
                    plies += 1
                    if plies == TRAPDOOR_PLY:
                        for sq in chess.SquareSet(RIM_BB):
                            board.remove_piece_at(sq)
                        board.castling_rights = 0
                        board.ep_square = None
                else:
                    p = board.remove_piece_at(chess.parse_square(mv[:2]))
                    if len(mv) == 5:
                        p = chess.Piece(PROMO_MAP[mv[4]], p.color)
                    board.set_piece_at(chess.parse_square(mv[2:4]), p)
                    board.turn = not board.turn
                    board.ep_square = None
                    board.castling_rights = 0
                    plies += 1
            left = max(0, TRAPDOOR_PLY - plies)
            fen = board.fen(en_passant="legal") if left > 0 else board.fen(en_passant="fen")
            res = query_position(conn, fen, left)
            print(json.dumps(res, indent=2))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
