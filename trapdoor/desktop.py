"""Local B95 desktop launcher. The native engine runs alongside the board."""
import argparse
import ctypes
import errno
import hashlib
from http.server import ThreadingHTTPServer
from pathlib import Path
import signal
import sys
from threading import Thread
import tkinter as tk
from tkinter import messagebox, ttk
import webbrowser

from engine import BINARY
from serve import Handler, board_session

TITLE = "Trapdoor Chess"
PORT = 18765  # A consistent origin preserves the last game in the browser.


class DesktopHandler(Handler):
    def log_message(self, *args):
        # A windowed Windows app has no standard error stream.
        if sys.stderr is not None:
            super().log_message(*args)


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"


def listen(port):
    try:
        return LocalServer(("127.0.0.1", port), DesktopHandler)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        # Never send a player to a different program occupying our port.
        return LocalServer(("127.0.0.1", 0), DesktopHandler)


def packaged_engine(executable, windows, avx2=False):
    if windows:
        name = "B95-avx2.exe" if avx2 else "B95.exe"
        return executable.parent / "_internal" / name
    return executable.parents[1] / "Helpers" / "B95"


def engine_path():
    if not getattr(sys, "frozen", False):
        return BINARY
    windows = sys.platform == "win32"
    # PF_AVX2_INSTRUCTIONS_AVAILABLE. Older Windows versions return false.
    avx2 = windows and ctypes.windll.kernel32.IsProcessorFeaturePresent(40)
    return packaged_engine(Path(sys.executable), windows, avx2)


def controller(root, url, auto_open):
    root.title(TITLE)
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=20)
    frame.grid()
    badge = Path(__file__).with_name("badge.png")
    if badge.is_file():
        image = tk.PhotoImage(file=str(badge))
        root.iconphoto(True, image)
        ttk.Label(frame, image=image).grid(row=0, column=0, rowspan=2, padx=(0, 14))
    ttk.Label(frame, text=TITLE, font=("TkDefaultFont", 16, "bold")).grid(row=0, column=1, sticky="sw")
    ttk.Label(frame, text="Champion  ·  B95").grid(row=1, column=1, sticky="nw")
    ttk.Label(frame, text="Keep this window open while you play.").grid(
        row=2, column=0, columnspan=2, pady=(18, 6))
    address = ttk.Entry(frame, width=32, justify="center")
    address.insert(0, url)
    address.configure(state="readonly")
    address.grid(row=3, column=0, columnspan=2, sticky="ew")
    actions = ttk.Frame(frame)
    actions.grid(row=4, column=0, columnspan=2, sticky="e", pady=(18, 0))

    def launch():
        if not webbrowser.open(url):
            messagebox.showinfo(TITLE, f"Open this address in your web browser.\n\n{url}", parent=root)

    ttk.Button(actions, text="Quit", command=root.quit).pack(side="left", padx=(0, 8))
    ttk.Button(actions, text="Open board", command=launch, default="active").pack(side="left")
    root.protocol("WM_DELETE_WINDOW", root.quit)
    root.bind("<Return>", lambda event: launch())
    if sys.platform == "darwin":
        root.createcommand("tk::mac::Quit", root.quit)
        root.createcommand("tk::mac::ReopenApplication", launch)

    def tick():
        # Let Python handle SIGTERM even with the native event loop idle.
        root.after(250, tick)

    signal.signal(signal.SIGTERM, lambda *_: root.quit())
    tick()
    root.deiconify()
    if auto_open:
        root.after(150, launch)
    root.mainloop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    root = tk.Tk()
    root.withdraw()
    try:
        binary = engine_path()
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        identity = dict(edition="B95", step=1728, sha256=digest)
        server = listen(args.port)
        with board_session(server, binary, identity=identity) as url:
            if len(server.lookup(None, ())["legal"]) != 20:
                raise RuntimeError("The engine did not load the starting position.")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            thread.start()
            try:
                controller(root, url, not args.no_browser)
            finally:
                server.shutdown()
                thread.join()
    except Exception as exc:
        messagebox.showerror(TITLE, f"Could not start the board. Extract the whole ZIP and try again.\n\n{exc}",
                             parent=root)
        return 1
    finally:
        root.destroy()
    return 0


if __name__ == "__main__":
    sys.exit(main())
