param(
    [Parameter(Mandatory=$true)][string]$OutExe,
    [switch]$DebugBuild,
    [switch]$NoNNUE,
    [switch]$BuildEndgameTest,
    [switch]$LTO,
    [string[]]$ExtraFlags = @(),
    [int]$Jobs = 8
)

$ErrorActionPreference = "Stop"

# Locate g++ if not already on PATH
$gxx = (Get-Command g++ -ErrorAction SilentlyContinue).Source
if (-not $gxx) {
    $candidates = @(
        @(Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Recurse -Filter "g++.exe" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName),
        "C:\msys64\ucrt64\bin\g++.exe",
        "C:\msys64\mingw64\bin\g++.exe"
    ) | ForEach-Object { $_ } | Where-Object { $_ -and (Test-Path $_) }
    $candidates = @($candidates)
    if ($candidates.Count -gt 0) {
        $gxx = [string]$candidates[0]
        $env:PATH = "$(Split-Path $gxx -Parent);$env:PATH"
    } else {
        throw "g++ not found"
    }
}

$srcDir = Join-Path $PSScriptRoot "Source and licenses\src"
$objDir = Join-Path $PSScriptRoot ("builds\obj_" + [System.IO.Path]::GetFileNameWithoutExtension($OutExe))
if (Test-Path $objDir) { Remove-Item -Recurse -Force $objDir }
New-Item -ItemType Directory -Force -Path $objDir | Out-Null
New-Item -ItemType Directory -Force -Path (Split-Path $OutExe -Parent) | Out-Null

$srcs = @(
    "benchmark.cpp", "bitbase.cpp", "bitboard.cpp", "endgame.cpp", "evaluate.cpp", "main.cpp",
    "material.cpp", "misc.cpp", "movegen.cpp", "movepick.cpp", "pawns.cpp", "position.cpp", "psqt.cpp",
    "search.cpp", "thread.cpp", "timeman.cpp", "tt.cpp", "uci.cpp", "ucioption.cpp", "tune.cpp",
    "syzygy/tbprobe.cpp", "partner.cpp", "parser.cpp", "piece.cpp", "variant.cpp", "xboard.cpp"
)

if (-not $NoNNUE) {
    $srcs += @(
        "nnue/evaluate_nnue.cpp",
        "nnue/features/half_ka_v2.cpp",
        "nnue/features/half_ka_v2_variants.cpp"
    )
}

# Filter to files that actually exist (supports removing unused files later)
$srcs = $srcs | Where-Object { Test-Path (Join-Path $srcDir $_) }

$commonFlags = @(
    "-std=c++17", "-DIS_64BIT", "-DUSE_POPCNT", "-DUSE_PREFETCH",
    "-msse", "-msse2", "-mssse3", "-msse4.1", "-mavx2",
    "-DNNUE_EMBEDDING_OFF", "-Wall", "-Wextra", "-Wcast-qual", "-fno-exceptions",
    "-I$srcDir"
)
if ($DebugBuild) {
    $flags = @("-O1", "-g") + $commonFlags + $ExtraFlags
} else {
    $flags = @("-O3", "-DNDEBUG") + $commonFlags + $ExtraFlags
}
if ($LTO) {
    $flags += @("-flto", "-march=native")
}

$sw = [System.Diagnostics.Stopwatch]::StartNew()
Write-Host "Compiling $($srcs.Count) files with $gxx (Jobs=$Jobs, Debug=$($DebugBuild.IsPresent), NoNNUE=$($NoNNUE.IsPresent))..."

# Parallel compile using RunspacePool (PowerShell 5.1 friendly & fast)
$pool = [runspacefactory]::CreateRunspacePool(1, $Jobs)
$pool.Open()
$tasks = @()

foreach ($rel in $srcs) {
    $inFile = Join-Path $srcDir $rel
    $objName = ($rel -replace '[\\/]', '_') + ".o"
    $outObj = Join-Path $objDir $objName

    $ps = [powershell]::Create().AddScript({
        param($gxx, $flags, $inFile, $outObj)
        $out = & $gxx @flags -c $inFile -o $outObj 2>&1
        return [PSCustomObject]@{
            File = $inFile
            Obj = $outObj
            ExitCode = $LASTEXITCODE
            Output = ($out -join "`n")
        }
    }).AddArgument($gxx).AddArgument($flags).AddArgument($inFile).AddArgument($outObj)
    $ps.RunspacePool = $pool
    $tasks += [PSCustomObject]@{ PS = $ps; Handle = $ps.BeginInvoke(); Rel = $rel }
}

$objs = @()
$failed = $false
foreach ($t in $tasks) {
    $res = $t.PS.EndInvoke($t.Handle)
    $t.PS.Dispose()
    if ($res.ExitCode -ne 0) {
        Write-Host "FAILED: $($t.Rel)`n$($res.Output)" -ForegroundColor Red
        $failed = $true
    } elseif ($res.Output) {
        # Show warnings only if concise
        # Write-Host "WARN ($($t.Rel)): $($res.Output)" -ForegroundColor Yellow
    }
    $objs += $res.Obj
}
$pool.Close()
$pool.Dispose()

if ($failed) { throw "Compilation failed." }

Write-Host "Linking $OutExe..."
$linkArgs = $objs + @("-o", $OutExe, "-static", "-pthread")
if ($LTO) {
    $linkArgs += @("-flto=auto")
}
$prevEAP = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$linkOut = & $gxx @linkArgs 2>&1
$linkRC = $LASTEXITCODE
$ErrorActionPreference = $prevEAP
if ($linkRC -ne 0) {
    Write-Host ($linkOut -join "`n") -ForegroundColor Red
    throw "Link failed."
}

if (-not $DebugBuild) {
    $strip = Join-Path (Split-Path $gxx -Parent) "strip.exe"
    if (Test-Path $strip) { & $strip $OutExe }
}

if ($BuildEndgameTest) {
    $testExe = Join-Path (Split-Path $OutExe -Parent) "test-trapdoor-endgames.exe"
    $testSrc = Join-Path $PSScriptRoot "Source and licenses\tests\trapdoor_endgames.cpp"
    $nonMainObjs = $objs | Where-Object { $_ -notlike "*main.cpp.o" }
    Write-Host "Linking $testExe..."
    $tOut = & $gxx @flags $testSrc @nonMainObjs -o $testExe -static -pthread 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Host ($tOut -join "`n") -ForegroundColor Red
        throw "Endgame test link failed."
    }
}

$sw.Stop()
$sizeKB = [math]::Round((Get-Item $OutExe).Length / 1KB)
Write-Host ("Built {0} ({1} KB) in {2:N1}s" -f $OutExe, $sizeKB, $sw.Elapsed.TotalSeconds) -ForegroundColor Green
