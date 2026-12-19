"""Run from the repository root with python3 tests/trapdoor.py (requires chess)."""
import json
import os
import random
import re
import sys
import unittest
from pathlib import Path

import chess

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "trapdoor"))
from engine import BINARY, Engine
from serve import analyze, replay, validate
from match import opening_set, summary

WEIGHTS = json.loads(os.environ.get("TRAPDOOR_TEST_WEIGHTS", "{}"))

RIM = chess.BB_RANK_1 | chess.BB_RANK_8 | chess.BB_FILE_A | chess.BB_FILE_H
LAST = "r3k2r/ppp2ppp/8/3pP3/8/8/3K1PPP/R6R b kq - 0 12"


def legal(board):
    """Independent model: filter normal chess destinations, then expand promotions."""
    if board.ply() < 24:
        return list(board.legal_moves)
    if board.kings.bit_count() < 2:
        return []
    pending = board.pieces_mask(chess.PAWN, board.turn) & (
        chess.BB_RANK_7 if board.turn else chess.BB_RANK_2)
    if pending:
        s = chess.lsb(pending)
        return [chess.Move(s, s, p) for p in range(2, 6)]
    if board.is_insufficient_material() and not board.was_into_check():
        return []
    moves = []
    for m in board.legal_moves:
        if chess.BB_SQUARES[m.to_square] & RIM:
            continue
        if (board.piece_type_at(m.from_square) == chess.PAWN
                and chess.square_rank(m.to_square) == (6 if board.turn else 1)):
            moves.extend(chess.Move(m.from_square, m.to_square, p) for p in range(2, 6))
        else:
            moves.append(m)
    return moves


def play(board, move):
    board = board.copy(stack=False)
    if move.from_square == move.to_square:
        board.set_piece_at(move.to_square, chess.Piece(move.promotion, board.turn))
        return board
    board.push(move)
    if board.ply() == 24:
        for s in chess.scan_forward(board.occupied & RIM):
            board.remove_piece_at(s)
            board.halfmove_clock = 0
        board.castling_rights = 0
        if board.ep_square is not None and (chess.BB_SQUARES[board.ep_square] & RIM
                                            or not board.has_pseudo_legal_en_passant()):
            board.ep_square = None
    return board


def perft(board, depth):
    if depth == 1:
        return len(legal(board))
    return sum(perft(play(board, m), depth - 1) for m in legal(board))


class Trapdoor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = Engine(os.environ.get("ENGINE", BINARY), weights=WEIGHTS)
        cls.addClassCleanup(cls.engine.close)

    def test_deadline_and_keys(self):
        cycle = ["g1f3", "g8f6", "f3g1", "f6g8"]
        states = [self.engine.state(None, cycle * i) for i in range(7)]
        self.assertEqual([s["left"] for s in states], list(range(24, -1, -4)))
        self.assertEqual(len({s["key"] for s in states}), 7)
        self.assertTrue(all(s["result"] == "*" for s in states[:-1]))
        self.assertEqual(states[-1]["result"], "1/2-1/2")
        self.assertFalse(states[-1]["legal"])
        before = self.engine.state(None, cycle * 5 + cycle[:3])
        self.assertNotIn("*", before["fen"])
        self.assertEqual(states[-1]["fen"], "********/*pppppp*/*6*/*6*/*6*/*6*/*PPPPPP*/******** w - - 0 13")
        self.assertEqual(before, self.engine.state(before["fen"]))

    def test_survival(self):
        for m, result in [("e8g8", "1-0"), ("e8c8", "1-0"), ("e8d7", "*"), ("e8e7", "*")]:
            s = self.engine.state(LAST, [m])
            self.assertEqual(s["result"], result)
            self.assertEqual(s, self.engine.state(s["fen"]))
        self.assertEqual(self.engine.state("4k3/8/8/8/8/8/8/4K3 b - - 0 12", ["e8e7"])["result"], "0-1")
        self.assertEqual(self.engine.state("4k3/8/8/8/8/8/4K3/8 b - - 0 12", ["e8e7"])["reason"], "material")
        self.assertEqual(self.engine.state(None, "f2f3 e7e5 g2g4 d8h4".split())["reason"], "checkmate")

    def test_check_restored(self):
        fen = "r7/4k3/8/8/8/8/3K4/2R5 b - - 0 12"
        self.assertEqual(self.engine.state(fen)["legal"]["a8d8"], "Rd8")
        self.assertFalse(self.engine.state(fen, ["a8d8"])["check"])
        self.assertEqual(self.engine.state(fen, ["a8a2"])["reason"], "material")
        fen = "8/4k3/1r6/8/8/8/3K4/2R5 b - - 0 12"
        self.assertTrue(self.engine.state(fen, ["b6d6"])["check"])

    def test_pawns(self):
        fen = "8/3p1k2/8/4P3/8/8/3K4/8 b - - 0 12"
        self.assertIn("e5d6", self.engine.state(fen, ["d7d5"])["legal"])
        # First the advancing pawn falls, then the only possible capturer falls.
        for pos, move in [("8/p4k2/8/1P6/8/8/3K4/8 b - - 0 12", "a7a5"),
                          ("8/1p3k2/8/P7/8/8/3K4/8 b - - 0 12", "b7b5")]:
            self.assertIn(" w - - ", self.engine.state(pos, [move])["fen"])
        for side, move in [("w", "c6c7"), ("b", "e3e2")]:
            s = self.engine.state(f"8/5k2/2P5/8/8/4p3/2K5/8 {side} - - 0 13")
            self.assertEqual({m for m in s["legal"] if m.startswith(move)}, {move+x for x in "qrbn"})

    def test_promotion_analysis(self):
        game = replay({"fen": "8/2P5/5k2/8/8/8/2K5/8 b - - 0 12",
                       "moves": ["Kf7"]}, self.engine.state)
        updates = []
        # As on the board, look up SAN on a separate UCI stream while searching.
        with Engine(os.environ.get("ENGINE", BINARY), weights=WEIGHTS) as lookup:
            analyze(self.engine, game, 1, 4, lookup.state, updates.append)
        final = updates[-1]
        self.assertEqual({r["moves"][0] for r in final["lines"]}, set(game["legal"]))
        self.assertEqual(final["lines"][0]["san"][1][-3:], "xf7")
        won = replay({"fen": game["start"], "moves": ["Kf7", "c7=Q", "Qxf7"]}, self.engine.state)
        self.assertEqual(won["result"], "1-0")
        # Moving something else instead is legal and still gives check.
        check = self.engine.state(game["fen"], ["c7c7q", "c2b2"])
        self.assertTrue(check["check"])
        self.assertEqual(check, self.engine.state(check["fen"]))
        # Black's pawn must wait until its owner actually gets the move.
        wait = "8/2k5/8/8/4K3/8/2p5/8 w - - 0 13"
        self.assertIn("e4f4", self.engine.state(wait)["legal"])
        self.assertIn("c2c2n", self.engine.state(wait, ["e4f4"])["legal"])

    def test_match_suites(self):
        seen = set()
        for suite in ("dev", "confirm", "time", "deep"):
            lines = opening_set(suite)
            self.assertEqual(len(lines), 128)
            for line in lines:
                board = chess.Board()
                for m in line.split():
                    board.push_uci(m)
                self.assertNotIn(board.board_fen(), seen)
                seen.add(board.board_fen())
        games = [dict(candidate=side, score=score, reason=reason, opening=str(i // 2))
                 for i, (side, score, reason) in enumerate([
                     ("white", "W", "drop"), ("black", "W", "capture"),
                     ("white", "D", "material"), ("black", "L", "checkmate"),
                     ("white", "D", "limit"), ("black", "L", "checkmate")])]
        stats = summary(games)
        self.assertEqual(stats["pairs"], 2)
        self.assertEqual(stats["score"], 0.625)
        self.assertEqual(stats["reasons"]["limit"], 1)

    def test_repeat_drop_search(self):
        # A capture sequence can enter full search from several plies into quiescence.
        # A new game must not inherit the previous search's killer moves or move counts.
        for prefix, nodes in [
            ("g1f3 d7d5 d2d3 g7g6 b1d2 f7f5 g2g3 b8d7 f1g2 e7e5 "
             "d2b3 f8d6 c2c3 g8f6 c1e3 e8g8 e1d2 d8e7 d1c2", 75000),
            ("g1f3 d7d5 g2g3 c8f5 e2e3 b7b6 f1e2 b8d7 e2b5 e7e6 e1g1 d8f6 g1g2 f8b4 d1e2", 20000),
        ]:
            with self.subTest(prefix=prefix):
                traces = []
                for _ in range(3):
                    self.engine.new_game()
                    self.engine.position(None, prefix.split())
                    lines = []
                    best = self.engine.search(f"nodes {nodes}", callback=lines.append)
                    trace = []
                    for line in lines:
                        if line.startswith("info depth ") and " pv " in line:
                            info, pv = line.split(" pv ", 1)
                            moves = pv.split()
                            self.assertTrue(moves)
                            trace.append((info.split(" nps ")[0], moves))
                    self.assertTrue(trace)
                    traces.append((best, trace))
                self.assertEqual(traces[1:], traces[:-1])
                for _, moves in traces[0][1]:
                    replay({"moves": prefix.split() + moves}, self.engine.state)

    def test_repetition(self):
        fen = "8/3k4/8/8/8/8/3K1P2/8 w - - 0 13"
        cycle = ["d2c2", "d7c7", "c2d2", "c7d7"]
        self.assertEqual(self.engine.state(fen, cycle)["result"], "*")
        self.assertEqual(self.engine.state(fen, cycle*2)["reason"], "repetition")
        self.assertEqual(self.engine.state(fen.replace("0 13", "99 13"), cycle[:1])["reason"], "fifty")

    def test_perft(self):
        # Castling, en passant, promotion onto the falling rim, captures,
        # quiet rescues and 6x6 evasions. Check every root branch separately.
        for fen, depth in [
            (LAST, 4),
            ("8/2P5/5k2/8/8/8/2K5/8 b - - 0 12", 4),
            ("8/2k5/8/8/4K3/8/2p5/8 b - - 0 13", 3),
            ("4k3/1p6/8/2P5/8/6K1/4p3/R2R4 b - - 0 12", 3),
            ("8/2k5/8/8/4pP2/8/1K2p3/3R4 b - f3 0 12", 3),
            ("4k3/2pp1pp1/8/8/3P4/8/2P2P2/3QK3 w - - 0 12", 3),
            ("8/1r2k3/2P3P1/8/2Q5/5p2/2K1B3/8 b - - 0 13", 3),
        ]:
            with self.subTest(fen=fen):
                board = chess.Board(fen)
                self.assertTrue(board.is_valid(), board.status())
                expected = {m.uci(): perft(play(board, m), depth-1) for m in legal(board)}
                self.engine.position(fen)
                self.engine.send(f"go perft {depth}")
                lines = []
                self.engine.until("Nodes searched:", lines.append)
                got = {s.split(":")[0]: int(s.split(": ")[1]) for s in lines if ": " in s and not s.startswith("info")}
                self.assertEqual(got, expected)

    def test_random_trajectories(self):
        rng = random.Random(42)
        seen = 0
        for _ in range(40):
            board, history = chess.Board(), []
            for ply in range(60):
                s = self.engine.state(None, history)
                moves = legal(board)
                self.assertEqual(set(s["legal"]), {m.uci() for m in moves}, history)
                self.assertEqual(s["check"], board.is_check(), history)
                self.assertEqual(s["left"], max(24-ply, 0))
                placement, rest = s["fen"].split(" ", 1)
                placement = re.sub(r"[1-8]+", lambda m: str(sum(map(int, m[0]))), placement.replace("*", "1"))
                plain = chess.Board(placement + " " + rest)
                self.assertEqual(plain.fen(en_passant="xfen"), board.fen(en_passant="xfen"), history)
                if ply in (22, 23, 24, 25, 40):
                    self.assertEqual(s["key"], self.engine.state(s["fen"])["key"])
                seen += ply >= 24
                if not moves or s["result"] != "*":
                    break
                rescue = [m for m in moves if board.piece_type_at(m.from_square) == chess.KING
                          and not chess.BB_SQUARES[m.to_square] & RIM]
                m = rng.choice((rescue if 14 <= ply < 24 else []) or moves)
                history.append(m.uci())
                board = play(board, m)
        self.assertGreater(seen, 600)

    def test_endgame_scores(self):
        # The table applies to both colours and respects the fifty-move limit.
        for fen, score in [
            ("8/3k4/8/8/2Q5/8/3K4/8 w - - 0 13", "mate 5"),
            ("8/3k4/8/8/2Q5/8/3K4/8 w - - 99 13", "cp 0"),
            ("8/1k6/3r4/8/8/5K2/8/8 b - - 0 13", "mate 10"),
            ("8/5k2/2P5/8/8/8/2K5/8 w - - 99 13", "mate 6"),
            ("8/1k6/1P6/1K6/8/8/8/8 w - - 0 13", "cp 0"),
        ]:
            self.engine.position(fen)
            lines = []
            self.engine.search("depth 1", callback=lines.append)
            self.assertIn("score " + score + " ", lines[-1])

    def test_free_promotion(self):
        for fen, prefix, choice, capture, result in [
            ("8/2P5/5k2/8/8/8/2K5/8 b - - 7 12", ["f6f7"], "c7c7q", "c7f7", "1-0"),
            ("8/2Pk4/8/8/8/8/2K5/8 w - - 0 13", [], "c7c7r", "c7d7", "1-0"),
            ("8/2P5/8/3k4/8/8/2K5/8 w - - 0 13", [], "c7c7n", "c7d5", "1-0"),
            ("8/2k5/8/8/4K3/8/2p5/8 b - - 8 13", [], "c2c2b", "c2e4", "0-1"),
        ]:
            s = self.engine.state(fen, prefix)
            self.assertEqual(set(s["legal"]), {choice[:4]+p for p in "qrbn"})
            lines = []
            best = self.engine.search("depth 3", callback=lines.append)
            self.assertIn("score mate 1 ", lines[-1])
            self.assertIn(" pv " + best + " " + capture, lines[-1])
            promoted = self.engine.state(fen, prefix + [choice])
            self.assertEqual(s["fen"].split()[1:], promoted["fen"].split()[1:])
            self.assertEqual(promoted, self.engine.state(validate(promoted["fen"])))
            self.assertEqual(self.engine.search("depth 2"), capture)
            end = self.engine.state(fen, prefix + [choice, capture])
            self.assertEqual((end["reason"], end["result"]), ("capture", result))
            self.assertFalse(end["legal"])
        fen = "8/2PP4/5k2/8/8/8/2K5/8 w - - 0 13"
        self.assertEqual(set(self.engine.state(fen, ["c7c7q"])["legal"]),
                         {"d7d7"+p for p in "qrbn"})
        self.engine.position(fen)
        lines = []
        self.engine.search("depth 3", multipv=4, callback=lines.append)
        for line in lines[-4:]:
            self.assertIn("score mate 1 ", line)
            self.assertIn(" d7d7n d7f6", line)
        fen = "8/2P2k2/8/3pP3/8/8/2K5/8 w - d6 0 13"
        self.assertIn("e5d6", self.engine.state(fen, ["c7c7q"])["legal"])
        fen = "8/2P2k2/8/2r5/8/8/2K5/8 w - - 0 13"
        self.assertNotIn("c7f7", self.engine.state(fen, ["c7c7q"])["legal"])

    def test_free_promotion_retreat(self):
        # A newly promoted slider can retreat and keep checking along the same rank.
        for fen, choice, retreat, block in [
            ("8/2P2k2/5n2/8/8/8/2K5/8 w - - 0 13", "c7c7r", "c7b7", "f6d7"),
            ("8/2k5/8/8/8/5N2/2p2K2/8 b - - 0 13", "c2c2q", "c2b2", "f3d2"),
        ]:
            with self.subTest(fen=fen):
                self.assertTrue(self.engine.state(fen, [choice])["legal"][retreat].endswith("+"))
                reply = self.engine.state(fen, [choice, retreat])
                self.assertTrue(reply["check"])
                self.assertEqual({m for m in reply["legal"] if m[:2] == block[:2]}, {block})
                self.assertEqual(reply, self.engine.state(reply["fen"]))

    def test_search(self):
        for fen, expected in [
            (LAST, {"e8e7", "e8d7"}),
            # Rb7 takes away every safe square without giving check.
            ("4k3/8/8/8/8/8/1R1K4/8 w - - 0 12", {"b2b7"}),
            ("4k3/3pp3/8/8/8/8/3K4/4Q3 b - - 0 12", {"e8f7"}),
            ("4k3/ppp2ppp/8/8/8/8/3P1PPP/R3K2R w KQ - 0 12", {"e1e2"}),
            ("8/1k6/8/2K5/8/3Q4/8/8 w - - 0 13", {"d3b5", "d3d7"}),
        ]:
            with self.subTest(fen=fen):
                s = self.engine.state(fen)
                m = self.engine.search("depth 6")
                self.assertIn(m, expected)
                self.assertEqual(s, self.engine.state(fen))

    def test_board(self):
        with self.assertRaises(ValueError):
            validate("8/8/8/8/8/8/8/8 w - - 0 12")
        with self.assertRaises(ValueError):
            validate("4k3/8/8/8/8/8/1K6/8 w - - 0 13")
        with self.assertRaises(ValueError):
            replay({"moves": ["e2e5"]}, self.engine.state)
        game = replay({"fen": LAST, "moves": ["Kd7"]}, self.engine.state)
        self.assertEqual(game["moves"], ["e8d7"])
        self.assertEqual(game["fen"], self.engine.state(validate(game["fen"]))["fen"])
        updates = []
        with Engine(os.environ.get("ENGINE", BINARY), threads=2, weights=WEIGHTS) as engine:
            analyze(engine, game, 1, 3, self.engine.state, updates.append)
        final = updates[-1]
        self.assertIn(final["best"], game["legal"])
        self.assertEqual(len(final["lines"]), 3)
        for row in final["lines"]:
            self.assertEqual(len(row["san"]), len(row["moves"]))
            self.assertEqual(row["san"][0], game["legal"][row["moves"][0]])

    def test_practice_positions(self):
        html = (Path(__file__).resolve().parents[1] / "trapdoor/web/index.html").read_text()
        practice = html.split('<select id="practice">')[1].split('</select>')[0]
        positions = re.findall(r'<option value="([^"]+)">', practice)
        answers = ["f1b5", "c6d4", "e1d2", "b3b4", "d4d6", "f7e8", "b2b2n b2c4",
                   "f3e5", "c7c7n c7e6", "b7c6", "b6e6", "d6c4"]
        self.assertEqual(len(positions), len(answers))
        for position, answer in zip(positions, answers):
            with self.subTest(answer=answer):
                fen = position[4:] if position.startswith("fen:") else ""
                moves = [] if fen else position.split()
                game = replay({"fen": fen, "moves": moves}, self.engine.state)
                self.assertEqual(game["result"], "*")
                for move in answer.split():
                    self.assertIn(move, game["legal"])
                    moves.append(move)
                    game = self.engine.state(fen or None, moves)

    def test_promotion_net(self):
        # Game 10 of board-clock. Check every reply after 12.Ne5+ and
        # every promotion, including the knight-only capture on e6.
        moves = ("e2e4 d7d5 b1c3 e7e5 f1b5 c8d7 d1e2 f8b4 g1f3 g8f6 e4d5 d8e7 "
                 "e2c4 a7a6 e1e2 a6b5 d5d6 d7c6 c3d5 e8d7 d6c7 e5e4 f3e5").split()
        b = chess.Board()
        for token in moves:
            b.push_uci(token)
        replies = {m.uci(): m for m in legal(b)}
        self.assertEqual(set(self.engine.state(None, moves)["legal"]), set(replies))
        wins = {}
        for reply, move in replies.items():
            after = play(b, move)
            prefix = moves + [reply]
            state = self.engine.state(None, prefix)
            if not after.kings & after.occupied_co[chess.BLACK]:
                self.assertEqual((state["reason"], state["result"]), ("drop", "1-0"))
                wins[reply] = "drop"
                continue
            self.assertEqual(set(state["legal"]), {m.uci() for m in legal(after)})
            wins[reply] = set()
            for promotion in legal(after):
                p = play(after, promotion)
                line = prefix + [promotion.uci()]
                self.assertEqual(set(self.engine.state(None, line)["legal"]), {m.uci() for m in legal(p)})
                for capture in legal(p):
                    if capture.to_square == p.king(chess.BLACK):
                        end = self.engine.state(None, line + [capture.uci()])
                        self.assertEqual((end["reason"], end["result"]), ("capture", "1-0"))
                        wins[reply].add(promotion.uci()[-1])
        self.assertEqual(wins, {"d7c8": "drop", "d7e8": "drop", "e7e5": {"q", "r"},
                                "d7d6": {"q", "b"}, "d7e6": {"n"}})

    def test_strength_matches(self):
        # Validate the saved evidence independently of the match runner.
        results = Path(__file__).resolve().parents[1] / "trapdoor/results/classical"
        for suite in ("confirm", "deep", "time"):
            games = json.loads((results / (suite + ".json")).read_text())
            meta = json.loads((results / (suite + ".meta.json")).read_text())
            self.assertEqual(summary(games), meta["summary"])
            self.assertEqual(meta["suite"], suite)
            self.assertEqual([g["opening"] for g in games[::2]],
                             opening_set(suite)[:len(games)//2])
            for game in games:
                moves = game["moves"].split()
                self.assertEqual(moves[:4], game["opening"].split())
                board = chess.Board()
                for token in moves:
                    move = next((m for m in legal(board) if m.uci() == token), None)
                    self.assertIsNotNone(move, (board.fen(), token))
                    board = play(board, move)
                self.check_result(game, self.engine.state(None, moves))

    def check_result(self, row, end):
        self.assertEqual(end["reason"], row["reason"])
        self.assertNotEqual(end["result"], "*")
        win = "1-0" if row["candidate"] == "white" else "0-1"
        score = "D" if end["result"] == "1/2-1/2" else "W" if end["result"] == win else "L"
        self.assertEqual(row["score"], score)

    def test_recorded_games(self):
        data = Path(__file__).resolve().parents[1] / "trapdoor/results/evaluation-250k.json"
        games = json.loads(data.read_text())
        self.assertEqual(len(games), 64)
        for number, row in enumerate(games, 1):
            moves = row["moves"].split()
            # Historical games 12 and 34 played on with a frozen b7 pawn.
            # Preserve their archive and test the exact point of divergence.
            legacy = number in (12, 34)
            if legacy:
                pending = self.engine.state(None, moves[:24])
                self.assertEqual(set(pending["legal"]), {"b7b7"+p for p in "qrbn"})
                self.assertNotIn(moves[24], pending["legal"])
                moves = moves[:24]
            board = chess.Board()
            for uci in moves:
                move = chess.Move.from_uci(uci)
                self.assertIn(move, legal(board), board.fen())
                board = play(board, move)
            end = self.engine.state(None, moves)
            if legacy:
                self.assertEqual(end["result"], "*")
                continue
            self.check_result(row, end)


if __name__ == "__main__":
    unittest.main(verbosity=2)
