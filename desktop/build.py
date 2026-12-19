"""Freeze the board and package separately compiled, native B95 engines."""
import argparse
import hashlib
import plistlib
from importlib.metadata import distribution
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
APP = "Trapdoor Chess"
VERSION = "1.2.0"
MAC = sys.platform == "darwin"
PLATFORM = "Mac" if MAC else "Windows-x64"


def icons(work):
    # Use the same falling square and open rim as the board's icon.svg.
    image = Image.new("RGBA", (1024, 1024))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((64, 64, 960, 960), radius=196, fill="#101922")
    for y in range(3):
        for x in range(3):
            if x == 1 and y:
                continue
            left, top = 206 + 221*x, 180 + 221*y
            draw.rounded_rectangle((left, top, left+170, top+170), 16, fill="#75d9cf")
    draw.rounded_rectangle((427, 469, 597, 639), 16, fill="#ffb666")
    draw.polygon([(427, 705), (597, 705), (512, 824)], fill="#ffb666")
    icon = work / ("board.icns" if MAC else "board.ico")
    image.save(icon)
    image.resize((56, 56), Image.Resampling.LANCZOS).save(work / "badge.png")
    return icon


def sources(target):
    """Ship the code needed to rebuild, without experiment logs or private state."""
    base = Path(sys.base_prefix)
    with ZipFile(target / "Source and licenses.zip", "w", ZIP_DEFLATED, compresslevel=9) as z:
        for pattern in ("Copying.txt", "AUTHORS", "src/Makefile", "src/**/*.h", "src/**/*.cpp",
                        "src/incbin/UNLICENCE", "src/variants.ini", "trapdoor/requirements.txt",
                        "trapdoor/engine.py", "trapdoor/serve.py", "trapdoor/desktop.py",
                        "trapdoor/match.py", "tests/trapdoor.py", "tests/trapdoor_endgames.cpp",
                        "trapdoor/results/evaluation-250k.json", "trapdoor/results/classical/*.json",
                        "desktop/*.py", "desktop/test_study.js", "desktop/*.txt", "desktop/*.md", "desktop/*.sh",
                        ".github/workflows/desktop.yml"):
            for path in ROOT.glob(pattern):
                z.write(path, path.relative_to(ROOT))
        for path in board_files():
            z.write(path, path.relative_to(ROOT))
        chess = distribution("chess")
        for file in chess.files:
            if str(file).startswith("chess/") and file.suffix == ".py":
                z.write(chess.locate_file(file), "dependencies/" + str(file))
        for package in ("chess", "pyinstaller"):
            dist = distribution(package)
            for file in dist.files:
                if ".dist-info/licenses/" in str(file):
                    z.write(dist.locate_file(file), f"licenses/{package}-{file.name}")
        z.write(base / ("lib/python3.13/LICENSE.txt" if MAC else "LICENSE.txt"), "licenses/Python.txt")
        for name in ("Tcl", "Tk"):
            directory = (base / f"Frameworks/{name}.framework/Resources" if MAC else
                         base / f"tcl/{name.lower()}8.6")
            license_file = directory / "license.terms"
            if license_file.exists():
                z.write(license_file, f"licenses/{name}.txt")


def board_files():
    return [ROOT / "trapdoor/web" / name for name in ("index.html", "study.js", "board.js", "board.css", "icon.svg", "pieces.svg")]


def package(work, out, engines):
    icon = icons(work)
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--windowed", "--onedir",
           "--noupx", "--name", APP, "--icon", str(icon), "--exclude-module", "PIL",
           "--add-data", f"{work / 'badge.png'}:."]
    for path in board_files():
        cmd.extend(["--add-data", f"{path}:web"])
    if MAC:
        cmd.extend(["--target-arch", "universal2", "--osx-bundle-identifier", "org.ellipsoul.trapdoor"])
    subprocess.run([*cmd, str(ROOT / "trapdoor/desktop.py")], cwd=work, check=True)
    stage = work / "package"
    stage.mkdir()
    if MAC:
        app = stage / (APP + ".app")
        (work / "dist" / app.name).rename(app)
        info = app / "Contents/Info.plist"
        metadata = plistlib.loads(info.read_bytes())
        metadata.update(CFBundleShortVersionString=VERSION, CFBundleVersion="3")
        info.write_bytes(plistlib.dumps(metadata))
        helpers = app / "Contents/Helpers"
        helpers.mkdir(exist_ok=True)
        combined = helpers / "B95"
        subprocess.run(["lipo", "-create", *engines, "-output", combined], check=True)
        if set(subprocess.check_output(["lipo", "-archs", combined], text=True).split()) != {"arm64", "x86_64"}:
            raise ValueError("Both Mac architectures are required.")
        subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", app], check=True)
        subprocess.run(["codesign", "--verify", "--strict", "--deep", app], check=True)
    else:
        stage = work / "dist" / APP
        for engine, name in zip(engines, ("B95.exe", "B95-avx2.exe"), strict=True):
            shutil.copy2(engine, stage / "_internal" / name)

    sources(stage)
    launcher = APP + (".app" if MAC else ".exe")
    (stage / "Start here.txt").write_text(
        f"Trapdoor Chess  ·  B95  ·  {VERSION}\n\nExtract the entire ZIP. Open {launcher}.\n"
        "The board opens in your default browser. Keep the small launcher window open.\n"
        "Choose Play as White or Play as Black to play. Select Quit in the launcher when finished.\n\n"
        "On the analysis board, try another move to add a variation. Select it and choose Make main line to promote it.\n"
        "Choose Infinite to keep analysing until you pause, move or leave analysis mode.\n\n"
        "The engine runs on your computer. No Python installation, account or internet connection is needed.\n"
        "Keep all files together. This build has no verified publisher signature.\n\n"
        "Based on Fairy-Stockfish. See Source and licenses.zip for the source, authors and GPLv3 license.\n",
        encoding="utf-8")
    archive = work / f"Trapdoor-Chess-B95-{VERSION}-{PLATFORM}.zip"
    if MAC:
        # Finder must restore PyInstaller's symlinks and executable bits.
        subprocess.run(["ditto", "-c", "-k", "--norsrc", stage, archive], check=True)
    else:
        with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=9) as z:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    z.write(path, path.relative_to(stage))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    out.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(archive, out / archive.name)
    (out / (archive.name + ".sha256")).write_text(f"{digest}  {archive.name}\n", encoding="ascii", newline="\n")
    print(archive.name, digest, archive.stat().st_size)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engines", nargs=2, type=Path, help="arm64 and Intel on Mac, x64 and AVX2 on Windows")
    parser.add_argument("--out", type=Path, default=ROOT / "apps")
    args = parser.parse_args()
    if sys.platform not in ("win32", "darwin"):
        parser.error("Build on macOS or Windows.")
    with TemporaryDirectory() as folder:
        package(Path(folder), args.out.resolve(), [p.resolve(strict=True) for p in args.engines])
