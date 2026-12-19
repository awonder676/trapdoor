# B95 desktop packages

The two files to share live in `apps/` after building. Send the entire ZIP for the player's computer. The ZIPs and local training files are excluded from Git.

| Computer | ZIP | Open after extracting |
|---|---|---|
| Apple silicon or Intel Mac | `Trapdoor-Chess-B95-1.2.0-Mac.zip` | `Trapdoor Chess.app` |
| Windows 10 or 11, Intel or AMD x64 | `Trapdoor-Chess-B95-1.2.0-Windows-x64.zip` | `Trapdoor Chess.exe` beside its `_internal` folder |

Use **Extract All** on Windows. Keep the launcher window open while playing. Select **Open board** to reopen the tab or **Quit** to stop the engine. Closing the tab alone leaves the launcher running. Use a current browser. The app requires no terminal, Python installation, account or remote server. The app has no verified publisher signature. A downloaded copy may trigger an operating system warning or be blocked by device policy.

The launcher normally listens on `127.0.0.1:18765`. If the port is occupied, it uses an available loopback port. The browser stores the last study, including variations and the selected line, separately per port. The app uses the embedded B95 defaults, up to four search threads and 128 MiB of hash. It has no training controls or dependency on a trainer checkpoint.

## Build

Use a clean source tree and a fresh virtual environment with 64-bit CPython 3.13 including Tk. Install `python -m pip install -r desktop/requirements.txt`. All commands start in the project root.

- On macOS use the universal2 Python.org distribution and the Xcode command line tools. Run `bash desktop/mac.sh`. This builds Apple silicon and Intel engines separately, combines them, then verifies the ad hoc signature. The Intel build uses SSE4.1 and POPCNT.
- On Windows use Git Bash with MinGW-w64 g++, strip, GNU Make and native Windows Python on PATH. On a build host with AVX2, run `bash desktop/windows.sh`. Both engines must pass the benchmark signature, rules tests and launcher tests. Windows selects the optimized executable when AVX2 is available and the baseline x64 executable otherwise.
- The package includes source and licenses in a separate inner archive. Rebuild from the extracted root with the same commands. The scripts use temporary directories and leave the normal board and trainer untouched.

## Test the ZIP

Run `node --test desktop/test_study.js` with Node 20 or newer to check the move tree. For end-to-end tests use Chrome and a separate test environment with `python -m pip install -r desktop/test-requirements.txt`. Run the applicable command.

```sh
python desktop/test_package.py apps/Trapdoor-Chess-B95-1.2.0-Mac.zip
python desktop/test_package.py apps/Trapdoor-Chess-B95-1.2.0-Mac.zip --intel
python desktop/test_package.py apps/Trapdoor-Chess-B95-1.2.0-Windows-x64.zip
```

The Intel option is for Apple silicon with Rosetta. The test checks the checksum, extracts to a path with spaces and non-ASCII characters and launches the packaged controller from outside the install folder with a restricted PATH. It suppresses the default browser launch and drives an isolated Chrome instance against the real server. It checks the selected binary digest, timed and infinite analysis, safe mode changes, both colours, nested variations, promotion to the main line, copy, import, reload, collapse, undo, free promotion and king capture. Finally it closes the controller during an infinite search and checks that the children and listening socket disappear.

On the private packaging branch the Windows workflow only uploads a ZIP after these checks pass. Retain its sibling SHA-256 file for verification. For the manual check, open the extracted app normally, confirm that your default browser opens automatically, play a move and quit. Installation prompts and publisher trust depend on the recipient's machine.
