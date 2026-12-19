"""Exercise the final ZIP, from native GUI startup to browser play and shutdown."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen
from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright
import psutil

MAC = sys.platform == "darwin"


def unpack(archive, folder):
    expected = Path(str(archive) + ".sha256").read_text().split()[0]
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == expected
    if MAC:
        subprocess.run(["ditto", "-x", "-k", archive, folder], check=True)
        bundle = folder / "Trapdoor Chess.app"
        subprocess.run(["codesign", "--verify", "--strict", "--deep", bundle], check=True)
        launcher = bundle / "Contents/MacOS/Trapdoor Chess"
        engine = bundle / "Contents/Helpers/B95"
        for binary in (launcher, engine):
            assert set(subprocess.check_output(["lipo", "-archs", binary], text=True).split()) == {"x86_64", "arm64"}
    else:
        with ZipFile(archive) as z:
            z.extractall(folder)
        launcher = folder / "Trapdoor Chess.exe"
        engine = folder / "_internal/B95.exe"
        assert engine.is_file()
        optimized = folder / "_internal/B95-avx2.exe"
        assert optimized.is_file()
        if ctypes.windll.kernel32.IsProcessorFeaturePresent(40):
            engine = optimized
    with ZipFile(folder / "Source and licenses.zip") as z:
        for required in ("src/search.cpp", "src/trapdoor_weights.h", "trapdoor/desktop.py", "trapdoor/web/study.js",
                         "Copying.txt", "dependencies/chess/__init__.py", "licenses/Python.txt"):
            assert required in z.namelist(), required
        assert not any("training/" in name for name in z.namelist())
    return launcher, engine


def wait_ready(process, url):
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Launcher exited with status {process.returncode}")
        try:
            with urlopen(url + "health", timeout=1) as response:
                if response.read() == b"trapdoor":
                    return
        except OSError:
            time.sleep(0.2)
    raise TimeoutError("No board server from packaged launcher")


def exercise_study(page):
    board = page.locator
    active = board("#history .active")
    make_main = board("#makeMain")

    def move(source, dest, san):
        board(f'[data-square="{source}"]').click()
        board(f'[data-square="{dest}"]').click()
        expect(active).to_have_text(san)

    def load(text):
        board("#load").click()
        board("#notation").fill(text)
        board("#importForm button.primary").click()

    def copied():
        board("#copyMoves").click()
        expect(board("#toast")).to_have_text("Copied to clipboard")
        return page.evaluate("navigator.clipboard.readText()")

    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    load("1. e4 e5 2. Nf3")
    expect(active).to_have_text("Nf3")
    board("#history").get_by_text("e4", exact=True).click()
    expect(active).to_have_text("e4")
    move("c7", "c5", "c5")
    expect(make_main).to_be_visible()
    move("b1", "c3", "Nc3")
    board("#prev").click()
    expect(active).to_have_text("c5")
    move("d2", "d4", "d4")
    expect(board("#history .variation .variation .active")).to_have_text("d4")
    notation = "1. e4 e5 (1... c5 2. Nc3 (2. d4)) 2. Nf3"
    assert copied() == notation
    board("#prev").click()
    expect(active).to_have_text("c5")
    page.reload()
    expect(active).to_have_text("c5")
    board("#nextMove").click()
    expect(active).to_have_text("d4")
    make_main.click()
    expect(make_main).to_be_hidden()
    promoted = "1. e4 c5 (1... e5 2. Nf3) 2. d4 (2. Nc3)"
    assert copied() == promoted
    page.reload()
    expect(active).to_have_text("d4")
    assert copied() == promoted
    board("#history").get_by_text("e4", exact=True).click()
    expect(active).to_have_text("e4")
    move("e7", "e5", "e5")
    board("#last").click()
    expect(active).to_have_text("Nf3")
    expect(board("#history button")).to_have_count(6)
    assert copied() == promoted
    load(notation)
    expect(board("#import")).not_to_be_visible()
    assert copied() == notation
    load("1. d4 (1. d5)")
    expect(board("#issue")).to_contain_text("Illegal move")
    board("#import button[data-close]").click()
    assert copied() == notation
    print("Branch creation, navigation, nested promotion, reload, reuse and notation round trip passed.")


def exercise_infinite(page):
    board = page.locator
    mode, seconds = board("#mode"), board("#seconds")
    board("#new").click()
    expect(board("#history button")).to_have_count(0)
    seconds.select_option("1")
    seconds.select_option("infinite")
    expect(board("#lines .line")).to_have_count(3, timeout=15000)
    expect(board("#activity")).to_have_text("Analysing")
    board("#toggle").click()
    expect(board("#activity")).to_have_text("Paused")
    board("#toggle").click()
    expect(board("#lines .line")).to_have_count(3, timeout=15000)
    board('[data-square="d2"]').click()
    board('[data-square="d4"]').click()
    expect(board("#history .active")).to_have_text("d4")
    expect(board("#lines .line")).to_have_count(3, timeout=15000)
    expect(seconds).to_have_value("infinite")
    for target in ("w", "b", "watch"):
        mode.select_option(target)
        expect(seconds).to_have_value("1")
        expect(board("#infinite")).to_be_disabled()
        if target == "w":
            expect(board("#history button")).to_have_count(2, timeout=15000)
            expect(board("#activity")).to_have_text("Your turn")
        elif target == "b":
            expect(board("#history button")).to_have_count(3, timeout=15000)
        else:
            expect(board("#history button").nth(3)).to_be_visible(timeout=15000)
        mode.select_option("study")
        expect(board("#infinite")).to_be_enabled()
        expect(seconds).to_have_value("1")
        if target != "watch":
            seconds.select_option("infinite")
            expect(board("#lines .line")).to_have_count(3, timeout=15000)
    print("Infinite analysis, pause, restart, position change and timed play in all three modes passed.")


def play(url, engine):
    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome")
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(url)
        board = page.locator
        expect(board("#engineName")).to_have_text("Champion · B95", timeout=15000)
        assert hashlib.sha256(engine.read_bytes()).hexdigest() in board("#engineName").get_attribute("title")
        expect(board("#board .square")).to_have_count(64)
        expect(board("#board .piece")).to_have_count(32)
        assert page.request.get(url + "pieces.svg").ok
        board("#seconds").select_option("1")
        expect(board("#activity")).to_have_text("Complete", timeout=15000)
        expect(board("#lines .line")).to_have_count(3)
        board("#mode").select_option("w")
        board('[data-square="d2"]').click()
        board('[data-square="d4"]').click()
        expect(board("#history button")).to_have_count(2, timeout=15000)
        expect(board("#history button").first).to_have_text("d4")
        expect(board("#activity")).to_have_text("Your turn")
        page.reload()
        expect(board("#history button")).to_have_count(2)
        board("#mode").select_option("study")
        exercise_study(page)
        exercise_infinite(page)
        board("#demo").click()
        expect(board("#count")).to_have_text("2 plies left")
        board("#nextMove").click()
        expect(board("#count")).to_have_text("1 ply left")
        board("#nextMove").click()
        expect(board("#board .gone")).to_have_count(28)
        expect(board("#count")).to_have_text("6 × 6")
        board("#prev").click()
        expect(board("#board .gone")).to_have_count(0)
        board("#load").click()
        board("#practice").select_option(label="Catch the king · White 13")
        board("#importForm button.primary").click()
        expect(board("#explain")).to_contain_text("Select c7")
        board('[data-square="c7"]').click()
        board('#promote [aria-label="knight"]').click()
        expect(board('[data-square="c7"]')).to_have_attribute("aria-label", "c7 White knight")
        board('[data-square="c7"]').click()
        board('[data-square="e6"]').click()
        expect(board("#turn")).to_have_text("White wins")
        board("#copyMoves").click()
        expect(board("#toast")).to_have_text("Copied to clipboard")
        notation = page.evaluate("navigator.clipboard.readText()")
        assert "13. c7=N" in notation and "13..." not in notation, notation
        board("#load").click()
        board("#notation").fill(notation)
        board("#importForm button.primary").click()
        expect(board("#import")).not_to_be_visible()
        expect(board("#turn")).to_have_text("White wins")
        board("#new").click()
        expect(board("#board .piece")).to_have_count(32)
        board("#mode").select_option("b")
        expect(board("#history button")).to_have_count(1, timeout=15000)
        expect(board("#activity")).to_have_text("Your turn")
        assert not errors, errors
        browser.close()
        print("Browser play, analysis, saved line, collapse, undo, free promotion and capture passed.")


def close_window(process):
    if MAC:
        process.terminate()  # The app routes SIGTERM to the same Quit handler.
        return
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(handle, _):
        pid = wintypes.DWORD()
        hwnd = wintypes.HWND(handle)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == process.pid and user32.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title, len(title))
            if title.value == "Trapdoor Chess":
                found.append(hwnd)
        return True

    user32.EnumWindows(visit, 0)
    assert len(found) == 1, "Expected one visible controller window"
    assert user32.PostMessageW(found[0], 0x10, 0, 0)  # WM_CLOSE, as from clicking X


def check(archive, intel):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "Chess Club – Löwe"
        launcher, engine = unpack(archive, folder)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}/"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "VIRTUAL_ENV"))}
        env["PATH"] = "/usr/bin:/bin" if MAC else str(Path(os.environ["SystemRoot"]) / "System32")
        args = [launcher, "--port", str(port), "--no-browser"]
        if intel:
            args = ["/usr/bin/arch", "-x86_64", *args]
        process = subprocess.Popen(args, cwd=tmp, env=env)
        try:
            wait_ready(process, url)
            play(url, engine)
            # Quit in the middle of a long analysis and check for orphaned engines.
            request = Request(url + "analyse", json.dumps(dict(seconds="infinite", mode="study", lines=1)).encode(),
                              {"Content-Type": "application/json"})
            with urlopen(request, timeout=15) as stream:
                assert json.loads(stream.readline())["lines"]
                children = psutil.Process(process.pid).children(recursive=True)
                assert len(children) >= 2
                close_window(process)
                assert process.wait(timeout=15) == 0
                _, alive = psutil.wait_procs(children, timeout=10)
                assert not alive, alive
            with socket.socket() as sock:
                assert sock.connect_ex(("127.0.0.1", port)) != 0
            print("Clean shutdown passed.", archive.name)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("zip", type=Path)
    parser.add_argument("--intel", action="store_true", help="Launch the Intel slice via Rosetta on Apple silicon")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run with Python assertions enabled.")
    check(args.zip.resolve(), args.intel)
