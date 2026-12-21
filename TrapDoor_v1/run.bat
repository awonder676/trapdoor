@echo off
rem Start the Trapdoor v1 board on this PC. Usage: run.bat [gen1 or gen2]
cd /d "%~dp0"
set GEN=%1
if "%GEN%"=="" set GEN=gen2
set PYTHONPATH=%~dp0dependencies;%~dp0trapdoor
set PYTHONDONTWRITEBYTECODE=1
python trapdoor\serve.py --engine engine\trapdoor_v1.exe --before-net nets\%GEN%\before.bin --six-net nets\%GEN%\six.bin --hash 1024 --studies-dir studies --open
