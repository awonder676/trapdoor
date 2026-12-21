"""Loopback-only board. Run python3 trapdoor/serve.py --open from the checkout."""
import argparse
from contextlib import contextmanager, nullcontext
import errno
from functools import lru_cache
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import select
import socket
import sqlite3
from threading import BoundedSemaphore, Event, Lock, Thread
import time
import webbrowser

import chess

from engine import BINARY, Engine, MOVE, pinned_engine
from game_db import query_position

DEFAULT_DB = Path(__file__).resolve().parents[1] / "results" / "trapdoor_games.db"
_TOP_STUDIES = Path(__file__).resolve().parents[2] / "My Studies"
DEFAULT_STUDIES = _TOP_STUDIES if _TOP_STUDIES.is_dir() else (Path(__file__).resolve().parents[1] / "studies")
FALLBACK_ENGINE = Path(__file__).resolve().parents[1] / "rr_bins" / "v0_stage1c.exe"

WEB = Path(__file__).with_name("web")
FILES = {"/icon.svg": ("icon.svg", "image/svg+xml"), "/": ("index.html", "text/html"), "/board.css": ("board.css", "text/css"),
         "/board.js": ("board.js", "text/javascript"), "/study.js": ("study.js", "text/javascript"),
         "/pieces.svg": ("pieces.svg", "image/svg+xml")}
def available_cpus():
    """Cores this process may use: affinity and container CPU quota, not the whole host.

    On rented containers os.cpu_count() reports every host core (e.g. 384) even when the
    quota allows 96, and oversubscribing threads slows the search down."""
    n = os.cpu_count() or 1
    try:
        n = min(n, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        pass
    for path in ("/sys/fs/cgroup/cpu.max", "/sys/fs/cgroup/cpu/cpu.cfs_quota_us"):
        try:
            text = Path(path).read_text().split()
            if path.endswith("cpu.max"):
                quota, period = text[0], text[1]
            else:
                quota = text[0]
                period = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text().split()[0]
            if quota not in ("max", "-1"):
                n = min(n, max(1, int(quota) // int(period)))
            break
        except (OSError, ValueError, IndexError):
            continue
    return n


CPUS = available_cpus()
THREADS = min(CPUS, 4)  # default; the page or --threads can raise it up to every core
HASH_MB = 128
HASH_CHOICES = (16, 64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384)
SEARCH_SLOTS = BoundedSemaphore(2)
RULES_LOCK = Lock()


def validate(fen):
    if not fen:
        return None
    parts = fen.split()
    if len(parts) != 6 or len(fen) > 150:
        raise ValueError("Use all six FEN fields, including the fullmove number.")
    placement, turn, rights, ep, half, full = parts
    if (not re.fullmatch(r"[prnbqkPRNBQK1-8*/]+", placement)
            or not re.fullmatch(r"-|K?Q?k?q?", rights)
            or not re.fullmatch(r"[0-9]{1,3}", half)
            or not re.fullmatch(r"[1-9][0-9]{0,3}", full)):
        raise ValueError("Invalid FEN fields.")
    after = int(full) >= 13
    if "*" in placement:
        ranks = placement.split("/")
        if (not after or len(ranks) != 8 or ranks[0] != "********" or ranks[-1] != "********"
                or any(not re.fullmatch(r"\*[^*]+\*", row) for row in ranks[1:-1])):
            raise ValueError("Only the outer ring disappears, starting on move 13.")
        placement = re.sub(r"[1-8]+", lambda m: str(sum(map(int, m[0]))), placement.replace("*", "1"))
    try:
        board = chess.Board(" ".join([placement, turn, rights, ep, half, full]))
    except ValueError:
        raise ValueError("Check the eight ranks, turn, castling and en passant fields.") from None
    rim = chess.BB_FILE_A | chess.BB_FILE_H | chess.BB_RANK_1 | chess.BB_RANK_8
    if after and board.occupied & rim:
        raise ValueError("After Black’s 12th move, all pieces must be on b2–g7.")
    status = board.status()
    if after:
        # A terminal position exported by the engine may have lost both kings.
        status &= ~(chess.STATUS_NO_WHITE_KING | chess.STATUS_NO_BLACK_KING | chess.STATUS_EMPTY)
        # Between a free choice and the normal move the newly promoted
        # piece may attack the opposing king. Keep other FEN checks intact.
        if status & chess.STATUS_OPPOSITE_CHECK:
            attackers = board.attackers_mask(board.turn, board.king(not board.turn))
            rank = chess.BB_RANK_7 if board.turn else chess.BB_RANK_2
            if attackers and not attackers & ~(rank & (board.queens | board.rooks |
                                                        board.bishops | board.knights)):
                status &= ~chess.STATUS_OPPOSITE_CHECK
    if status:
        raise ValueError("Illegal chess position. Check the kings, turn and special rights.")
    return board.fen(en_passant="fen")


def variation(state, moves, lookup):
    labels = []
    for i, move in enumerate(moves):
        if state["result"] != "*" or move not in state["legal"]:
            break
        labels.append(state["legal"][move])
        if i + 1 < len(moves):
            state = lookup(state["fen"], (move,))
    return labels


def replay(data, lookup):
    fen, moves = data.get("fen", ""), data.get("moves", [])
    if not isinstance(fen, str) or not isinstance(moves, list) or len(moves) > 600:
        raise ValueError("Use a FEN and up to 600 half-moves.")
    fen = validate(fen)
    played, labels = [], []
    state = lookup(fen, ())
    for index, token in enumerate(moves):
        if not isinstance(token, str) or len(token) > 16:
            raise ValueError("Invalid move.")
        move = token
        if not MOVE.fullmatch(token):
            norm = token.replace("0", "O").rstrip("+#!?")
            move = next((m for m, san in state["legal"].items() if san.rstrip("+#") == norm), None)
        if move not in state["legal"] or state["result"] != "*":
            raise ValueError(f"Illegal move at ply {index+1} ({token}).")
        labels.append(state["legal"][move])
        played.append(move)
        state = lookup(fen, tuple(played))
    return dict(state, start=fen or "", moves=played, labels=labels)


def analyze(engine, state, seconds, count, lookup, emit, should_stop=None):
    """Send complete PV sets, always scoring from White's point of view."""
    if state["result"] != "*":
        raise ValueError("This game is over.")
    sign = 1 if state["fen"].split()[1] == "w" else -1
    engine.position(state["start"], state["moves"])
    count = min(count, len(state["legal"]))
    lines = {}
    last = 0
    stats = {}

    def publish(best=None):
        nonlocal last
        if should_stop and should_stop():
            return
        last = time.monotonic()
        ordered = sorted(lines.values(), key=lambda row: row["rank"])
        if best and (not ordered or ordered[0]["moves"][0] != best):
            ordered = [r for r in ordered if r["moves"][0] == best] + [
                r for r in ordered if r["moves"][0] != best]
        rendered = [dict(row, san=variation(state, row["moves"], lookup)) for row in ordered]
        emit(dict(stats, lines=rendered, best=best))

    def update(line):
        if should_stop and should_stop():
            engine.stop()
            return
        if not line.startswith("info depth ") or " pv " not in line or " score " not in line:
            return
        words = line.split()
        index = words.index("score")
        rank = int(words[words.index("multipv") + 1]) if "multipv" in words else 1
        moves = words[words.index("pv") + 1:][:16]
        if not moves or moves[0] not in state["legal"]:
            return
        for k in ("depth", "seldepth", "nodes", "nps", "time", "hashfull"):
            if k in words:
                stats[k] = int(words[words.index(k) + 1])
        lines[rank] = dict(rank=rank, kind=words[index+1], value=int(words[index+2])*sign, moves=moves)
        if rank == count and time.monotonic() - last > 0.10:
            publish()

    limit = "infinite" if seconds == "infinite" else f"movetime {seconds * 1000}"
    best = engine.search(limit, count, update)
    if should_stop and should_stop():
        return
    if best not in state["legal"]:
        raise RuntimeError("Search did not return a legal move.")
    publish(best)


class PersistentAnalysisEngine:
    """Keep one engine process warm across moves so Hash/TT and threads are reused."""

    def __init__(self, binary, weights=None, nets=()):
        self.binary = binary
        self.weights = weights
        self.nets = tuple(nets or ())
        self._state_lock = Lock()
        self._search_lock = Lock()
        self._engine = None
        self._cfg = None
        self._gen = 0

    def preempt(self):
        with self._state_lock:
            self._gen += 1
            gen = self._gen
            eng = self._engine
        if eng is not None:
            eng.stop()
        return gen

    def is_stale(self, gen):
        return self._gen != gen

    def acquire(self, threads, hash_mb):
        cfg = (threads, hash_mb, self.nets)
        if self._engine is None or not self._engine.alive() or self._cfg != cfg:
            self._close_unlocked()
            eng = Engine(self.binary, threads=threads, hash_mb=hash_mb, weights=self.weights)
            for name, path in self.nets:
                eng.send(f"setoption name {name} value {path}")
            if self.nets:
                eng.send("isready")
                eng.until("readyok")
            with self._state_lock:
                self._engine = eng
                self._cfg = cfg
        return self._engine

    def clear_hash(self):
        gen = self.preempt()
        with self._search_lock:
            if self._engine is not None and self._engine.alive():
                self._engine.new_game()
        return gen

    def _close_unlocked(self):
        with self._state_lock:
            eng = self._engine
            self._engine = None
            self._cfg = None
        if eng is not None:
            eng.close()

    def close(self):
        self.preempt()
        with self._search_lock:
            self._close_unlocked()


@contextmanager
def stop_on_disconnect(connection, engine, stop_flag=None):
    """Stop the active search if the browser closes or aborts without killing the engine."""
    finished = Event()

    def watch():
        while not finished.wait(0.1):
            try:
                if not select.select([connection], [], [], 0)[0] or connection.recv(1, socket.MSG_PEEK):
                    continue
            except OSError:
                pass
            if stop_flag is not None:
                stop_flag.set()
            engine.stop()
            return

    thread = Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield
    finally:
        finished.set()
        thread.join()


def _study_id(name):
    # Clean human-readable filename (e.g. "e4 e5") safe on Windows/macOS/Linux; same name always overwrites.
    slug = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "", name.strip()).strip(" .")
    slug = re.sub(r"\s+", " ", slug)[:80]
    if not slug:
        raise ValueError("Enter a valid study name.")
    return slug


def _study_meta_dir(studies_dir):
    return Path(studies_dir) / ".meta"


def list_studies(studies_dir):
    sdir = Path(studies_dir) if studies_dir else None
    if not sdir or not sdir.is_dir():
        return []
    out = []
    seen = set()
    # Support both new .meta/*.study.json and legacy *.study.json in root
    candidates = list(_study_meta_dir(sdir).glob("*.study.json")) + list(sdir.glob("*.study.json"))
    for f in sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True):
        sid = f.name[:-len(".study.json")]
        if sid in seen:
            continue
        seen.add(sid)
        try:
            meta = json.loads(f.read_text(encoding="utf-8"))
            out.append(dict(
                id=sid,
                name=meta.get("name", sid),
                pgn=meta.get("pgn", ""),
                updated=meta.get("updated", int(f.stat().st_mtime)),
            ))
        except (OSError, ValueError):
            continue
    return out


class Handler(BaseHTTPRequestHandler):
    def headers_for(self, mime, size=None):
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        if size is not None:
            self.send_header("Content-Length", str(size))
        self.end_headers()

    def do_GET(self):
        if self.path == "/health":
            self.headers_for("text/plain", 8)
            return self.wfile.write(b"trapdoor")
        if self.path == "/config":
            nets = getattr(self.server, "nets", ())
            raw = json.dumps(dict(cpus=CPUS, threads=getattr(self.server, "threads", THREADS),
                                  hash=getattr(self.server, "hash_mb", HASH_MB), hash_choices=HASH_CHOICES,
                                  nets=[f"{name}: {Path(path).name}" for name, path in nets])).encode()
            self.headers_for("application/json", len(raw))
            return self.wfile.write(raw)
        if self.path == "/studies":
            raw = json.dumps(dict(studies=list_studies(getattr(self.server, "studies_dir", DEFAULT_STUDIES)))).encode()
            self.headers_for("application/json", len(raw))
            return self.wfile.write(raw)
        if self.path not in FILES:
            return self.send_error(404)
        name, mime = FILES[self.path]
        raw = (WEB / name).read_bytes()
        self.headers_for(mime, len(raw))
        self.wfile.write(raw)

    def emit(self, obj):
        self.wfile.write((json.dumps(obj) + "\n").encode())
        self.wfile.flush()

    def do_POST(self):
        host = self.headers.get("Host")
        allowed = ("/position", "/analyse", "/explorer", "/studies/save", "/studies/load", "/studies/delete")
        if (self.path not in allowed
                or host not in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")
                or self.headers.get("Origin", f"http://{host}") != f"http://{host}"
                or self.headers.get_content_type() != "application/json"):
            return self.send_error(403)
        self.headers_for("application/x-ndjson")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            max_size = 2 * 1024 * 1024 if self.path.startswith("/studies/") else 16384
            if not 0 < size <= max_size:
                raise ValueError("Invalid request length.")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object.")
            if self.path.startswith("/studies/"):
                sdir = Path(getattr(self.server, "studies_dir", DEFAULT_STUDIES))
                if self.path == "/studies/save":
                    name = str(data.get("name", "")).strip()
                    sid = _study_id(name)
                    sdir.mkdir(parents=True, exist_ok=True)
                    mdir = _study_meta_dir(sdir)
                    mdir.mkdir(parents=True, exist_ok=True)
                    pgn_text = str(data.get("pgn", ""))
                    pgn_doc = str(data.get("pgn_doc", "")).strip()
                    if not pgn_doc:
                        today = time.strftime("%Y.%m.%d")
                        hdrs = [
                            f'[Event "{name}"]',
                            '[Site "Trapdoor Chess"]',
                            f'[Date "{today}"]',
                            '[Round "?"]',
                            '[White "?"]',
                            '[Black "?"]',
                            '[Result "*"]',
                        ]
                        if data.get("fen"):
                            hdrs += ['[SetUp "1"]', f'[FEN "{data["fen"]}"]']
                        pgn_doc = "\n".join(hdrs) + "\n\n" + (pgn_text or "*") + ("" if not pgn_text else " *") + "\n"
                    rec = dict(
                        id=sid,
                        name=name,
                        fen=str(data.get("fen", "")),
                        root=data.get("root", {"children": []}),
                        moves=data.get("moves", []),
                        index=int(data.get("index", 0)),
                        pgn=pgn_text,
                        updated=int(time.time()),
                    )
                    (mdir / f"{sid}.study.json").write_text(json.dumps(rec, indent=2), encoding="utf-8")
                    (sdir / f"{sid}.pgn").write_text(pgn_doc + ("\n" if not pgn_doc.endswith("\n") else ""), encoding="utf-8")
                    # Remove any legacy root .study.json with same id
                    legacy = sdir / f"{sid}.study.json"
                    if legacy.is_file():
                        legacy.unlink()
                    return self.emit(dict(ok=True, id=sid, name=name, studies=list_studies(sdir)))
                if self.path == "/studies/load":
                    sid = _study_id(str(data.get("id", "")))
                    fp = _study_meta_dir(sdir) / f"{sid}.study.json"
                    if not fp.is_file():
                        fp = sdir / f"{sid}.study.json"
                    if not fp.is_file():
                        raise ValueError("Study not found.")
                    return self.emit(json.loads(fp.read_text(encoding="utf-8")))
                if self.path == "/studies/delete":
                    sid = _study_id(str(data.get("id", "")))
                    for fp in (_study_meta_dir(sdir) / f"{sid}.study.json", sdir / f"{sid}.study.json", sdir / f"{sid}.pgn"):
                        if fp.is_file():
                            fp.unlink()
                    return self.emit(dict(ok=True, studies=list_studies(sdir)))
            state = replay(data, self.server.lookup)
            if self.path == "/explorer":
                db_path = getattr(self.server, "db_path", DEFAULT_DB)
                if not db_path or not Path(db_path).exists():
                    return self.emit(dict(pos_key="", db_games=0, total=0, w=0, d=0, l=0,
                                          transpositions=0, moves=[], games=[]))
                conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
                try:
                    return self.emit(query_position(conn, state["fen"], state["left"]))
                finally:
                    conn.close()
            if self.path == "/position":
                if self.server.champion:
                    state["champion"] = self.server.champion
                return self.emit(state)
            seconds, count = data.get("seconds"), data.get("lines")
            timed = type(seconds) is int and seconds in (1, 3, 10, 30, 60)
            infinite = seconds == "infinite" and data.get("mode") == "study"
            if not (timed or infinite) or type(count) is not int or not 1 <= count <= 5:
                raise ValueError("Unsupported search settings.")
            threads = data.get("threads", getattr(self.server, "threads", THREADS))
            hash_mb = data.get("hash", getattr(self.server, "hash_mb", HASH_MB))
            if type(threads) is not int or not 1 <= threads <= CPUS:
                raise ValueError(f"Threads must be between 1 and {CPUS}.")
            if type(hash_mb) is not int or hash_mb not in HASH_CHOICES:
                raise ValueError("Unsupported hash size.")
            pool = self.server.analysis_pool
            gen = pool.preempt()
            disconnected = Event()
            with pool._search_lock:
                if pool.is_stale(gen):
                    return
                engine = pool.acquire(threads, hash_mb)
                if pool.is_stale(gen):
                    return
                should_stop = lambda: disconnected.is_set() or pool.is_stale(gen)
                with stop_on_disconnect(self.connection, engine, disconnected):
                    analyze(engine, state, seconds, count, self.server.lookup, self.emit, should_stop)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The browser changed position. Engine.__exit__ stops its search.
        except (ValueError, RuntimeError, OSError) as exc:
            self.emit(dict(error=str(exc)))


def champion(directory, state=None):
    if state is None:
        state = json.loads((directory / "state.json").read_text())
    binary = pinned_engine(directory, state)
    if not state["champion_step"]:
        raise ValueError("No challenger has passed both matches and the rules check yet.")
    if hashlib.sha256(binary.read_bytes()).hexdigest() != state["binary"]:
        raise ValueError("The training binary has changed.")
    return binary, state["champion"]


@contextmanager
def board_session(server, binary, weights=None, identity=None, db_path=None, studies_dir=None):
    """Keep the board and its cached rules process together for both launchers."""
    server.binary, server.weights = binary, weights
    server.champion = identity
    server.db_path = db_path if db_path is not None else DEFAULT_DB
    server.studies_dir = studies_dir if studies_dir is not None else DEFAULT_STUDIES
    server.analysis_pool = PersistentAnalysisEngine(binary, weights=weights, nets=getattr(server, "nets", ()))
    try:
        with server, Engine(binary, hash_mb=8, weights=weights) as rules:
            @lru_cache(maxsize=16384)
            def lookup(fen, moves):
                with RULES_LOCK:
                    return rules.state(fen, moves)

            server.lookup = lookup
            yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.analysis_pool.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--champion", action="store_true", help="Use the last promoted training weights")
    parser.add_argument("--training-dir", type=Path, default=Path(__file__).with_name("training"),
                        help="Checkpoint directory for --champion, including archived runs")
    parser.add_argument("--engine", type=Path, help="Override engine binary path")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB,
                        help="SQLite game database for the opening explorer")
    parser.add_argument("--studies-dir", type=Path, default=DEFAULT_STUDIES,
                        help="Directory to save/load annotated study PGNs")
    parser.add_argument("--threads", type=int, default=THREADS,
                        help=f"Default search threads (the page can change it; max {CPUS})")
    parser.add_argument("--hash", type=int, default=HASH_MB, choices=HASH_CHOICES, help="Default hash in MB")
    parser.add_argument("--before-net", type=Path, help="Trained pre-drop TDNN net for analysis")
    parser.add_argument("--six-net", type=Path, help="Trained post-drop TDNN net for analysis")
    args = parser.parse_args()
    if not 1 <= args.threads <= CPUS:
        parser.error(f"--threads must be between 1 and {CPUS}")
    nets = []
    for name, path in (("BeforeNNUE", args.before_net), ("SixNNUE", args.six_net)):
        if path:
            if not path.is_file():
                parser.error(f"Net not found: {path}")
            nets.append((name, str(path.resolve())))
    # Resolve so "./engine" is run from this folder, not looked up on PATH.
    binary, weights = (args.engine or (BINARY if BINARY.exists() else FALLBACK_ENGINE)).resolve(), None
    identity = None
    if args.champion:
        try:
            state = json.loads((args.training_dir / "state.json").read_text())
            binary, weights = champion(args.training_dir, state)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        identity = dict(edition=state.get("edition"), step=state["champion_step"], sha256=state["binary"])
        print("Using promoted weights", weights)
    if not binary.exists():
        parser.error("Build src/stockfish first or pass --engine <path>. See trapdoor/README.md.")
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as exc:
        if args.champion and exc.errno == errno.EADDRINUSE:
            parser.error("Port in use. Stop the old server or choose another --port.")
        if exc.errno != errno.EADDRINUSE or not args.open:
            raise
        # A second double-click should reopen the running board.
        connection = HTTPConnection("127.0.0.1", args.port, timeout=2)
        try:
            connection.request("GET", "/health")
            if connection.getresponse().read(9) != b"trapdoor":
                parser.error("Port in use by another app. Try --port 8766.")
        finally:
            connection.close()
        webbrowser.open(f"http://127.0.0.1:{args.port}/")
        return
    server.threads, server.hash_mb, server.nets = args.threads, args.hash, nets
    with board_session(server, binary, weights, identity, db_path=args.db, studies_dir=args.studies_dir) as url:
        print("Trapdoor Chess", url, f"| default {args.threads} threads, {args.hash} MB hash, {CPUS} cores",
              flush=True)
        for name, path in nets:
            print(f"{name}: {path}", flush=True)
        if args.db.exists():
            print("Opening DB:", args.db, flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
