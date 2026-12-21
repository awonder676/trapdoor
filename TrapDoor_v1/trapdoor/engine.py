"""Small, synchronous client for the Trap Door UCI engine. One owner per process."""
from pathlib import Path
import re
import subprocess
import sys
from threading import Lock, Timer

BINARY = Path(__file__).resolve().parents[1] / "src" / ("stockfish.exe" if sys.platform == "win32" else "stockfish")
MOVE = re.compile(r"[a-h][1-8][a-h][1-8][qrbn]?")


def pinned_engine(run, state):
    """A new engine can be pinned atomically without replacing the original."""
    if not state.get("edition"):
        return run / "stockfish"
    if not re.fullmatch(r"[0-9a-f]{64}", state["binary"]):
        raise ValueError("Invalid pinned engine digest.")
    return run / "engines" / state["binary"] / "stockfish"


class Engine:
    def __init__(self, binary=BINARY, threads=1, hash_mb=32, weights=None, timeout=None):
        self.process = subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL if sys.stderr is None else None,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                        text=True, bufsize=1)
        self.timer = Timer(timeout, self.process.kill) if timeout else None
        self._send_lock = Lock()
        self._multipv = None
        if self.timer:
            self.timer.start()
        try:
            self.send("uci")
            options = []
            self.until("uciok", options.append)
            self.send("setoption name UCI_Variant value trapdoor")
            self.send(f"setoption name Threads value {threads}")
            self.send(f"setoption name Hash value {hash_mb}")
            self.weights = {}
            for line in options:
                option = re.fullmatch(r"option name Trapdoor (.+) type spin default (\d+) min (\d+) max (\d+)", line)
                if option:
                    self.weights[option[1]] = tuple(map(int, option.groups()[1:]))
            for name, value in (weights or {}).items():
                if (name not in self.weights or type(value) is not int
                        or not self.weights[name][1] <= value <= self.weights[name][2]):
                    raise ValueError(f"Unsupported Trapdoor setting {name} = {value}. Check the build.")
                self.send(f"setoption name Trapdoor {name} value {value}")
            self.new_game()
        except BaseException:
            self.close()
            raise

    def send(self, command):
        if "\n" in command or "\r" in command:
            raise ValueError("Expected a single UCI command")
        with self._send_lock:
            self.process.stdin.write(command + "\n")
            self.process.stdin.flush()

    def stop(self):
        try:
            if self.process.poll() is None:
                self.send("stop")
        except (OSError, ValueError):
            pass

    def alive(self):
        return self.process.poll() is None

    def until(self, prefix, callback=None):
        for line in self.process.stdout:
            if line.startswith(prefix):
                return line.strip()
            if callback:
                callback(line.strip())
        raise RuntimeError(f"Engine stopped while waiting for {prefix} (exit {self.process.wait()})")

    def new_game(self):
        self.send("ucinewgame")
        self.send("isready")
        self.until("readyok")

    def position(self, fen, moves=()):
        if any(not MOVE.fullmatch(m) for m in moves):
            raise ValueError("Invalid move format")
        start = "fen " + fen if fen else "startpos"
        self.send("position " + start + (" moves " + " ".join(moves) if moves else ""))

    def state(self, fen=None, moves=()):
        self.position(fen, moves)
        self.send("trapstate")
        _, current, key, plies, check, reason, result, *choices = self.until("trapstate\t").split("\t")
        return dict(fen=current, key=key, left=int(plies), check=check == "1", reason=reason,
                    result=result, legal=dict(pair.split(":") for pair in choices))

    def search(self, limit, multipv=1, callback=None):
        if self._multipv != multipv:
            self.send(f"setoption name MultiPV value {multipv}")
            self._multipv = multipv
        self.send("go " + limit)
        return self.until("bestmove ", callback).split()[1]

    def close(self):
        if self.timer:
            self.timer.cancel()
        try:
            if self.process.poll() is None:
                self.send("quit")
                self.process.wait(timeout=3)
        except (subprocess.TimeoutExpired, BrokenPipeError):
            self.process.kill()
            self.process.wait()
        finally:
            self.process.stdin.close()
            self.process.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
