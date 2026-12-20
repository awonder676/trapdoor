param(
    [int]$Jobs = 12,
    [int]$Pairs = 64,
    [string]$TC = "10+0.1",
    [int]$Hash = 64,
    [switch]$AutoPush
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$env:PYTHONPATH = Join-Path $PSScriptRoot "dependencies"
New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot "results") | Out-Null

$matches = @(
    @{ Name = "v7_timeman";     Cand = "rr_bins\v7_timeman.exe";     Out = "results\v7_tm_vs_v0_10s" },
    @{ Name = "v8_predrop_nmp"; Cand = "rr_bins\v8_predrop_nmp.exe"; Out = "results\v8_nmp_vs_v0_10s" },
    @{ Name = "v9_tm_nmp";      Cand = "rr_bins\v9_tm_nmp.exe";      Out = "results\v9_tm_nmp_vs_v0_10s" }
)

$base = "rr_bins\v0_stage1c.exe"
$jsonOutputs = @()
$allOutputs = @()

foreach ($m in $matches) {
    $jsonOut = "$($m.Out).json"
    $pgnOut = "$($m.Out).pgn"
    $jsonOutputs += $jsonOut
    $allOutputs += $jsonOut
    $allOutputs += $pgnOut

    Write-Host "`n================================================================" -ForegroundColor Cyan
    Write-Host "Running $($m.Name) vs v0_stage1c ($($Pairs * 2) games @ $TC, jobs=$Jobs)" -ForegroundColor Cyan
    Write-Host "================================================================" -ForegroundColor Cyan

    python trapdoor\fast_match.py `
        --cand $m.Cand `
        --base $base `
        --tc $TC `
        --suite dev `
        --pairs $Pairs `
        --hash $Hash `
        --jobs $Jobs `
        --out $jsonOut `
        --pgn $pgnOut
    if ($LASTEXITCODE -ne 0) { throw "fast_match.py failed for $($m.Name)" }

    Write-Host "`n--- Audit: $($m.Name) ---" -ForegroundColor Yellow
    python trapdoor\check_pgn.py $jsonOut
}

Write-Host "`n================================================================" -ForegroundColor Green
Write-Host "COMPARISON TABLE (all vs v0_stage1c @ $TC, $($Pairs * 2) games each)" -ForegroundColor Green
Write-Host "================================================================" -ForegroundColor Green

$pyCmd = @"
import json, sys
print(f"{'Candidate':<16s} {'W/D/L':>11s} {'Score%':>7s} {'Elo (95% CI)':>16s} {'LLR':>7s} {'NPS (c/b)':>13s} {'TO':>3s} {'Penta':>18s}")
for path in sys.argv[1:]:
    s = json.load(open(path, encoding='utf-8'))['summary']
    st = s['stats']
    wdl = f"{s['wdl']['W']}/{s['wdl']['D']}/{s['wdl']['L']}"
    elo = f"{st['elo']:+.1f}+/-{st['elo_err']:.1f}"
    nps = f"{s['avg_nps_wall']['cand']//1000}k/{s['avg_nps_wall']['base']//1000}k"
    print(f"{s['candidate']['name'].replace('.exe',''):<16s} {wdl:>11s} {st['score']*100:>6.1f}% {elo:>16s} {st['sprt_llr']:>+7.2f} {nps:>13s} {s['timeouts']:>3d} {str(st['pentanomial']):>18s}")
"@
python -c $pyCmd @jsonOutputs

if ($AutoPush) {
    Write-Host "`nCommitting and pushing results to GitHub..." -ForegroundColor Cyan
    git add @allOutputs
    git commit -m "Add fast PC v7/v8/v9 vs v0_stage1c $TC ($($Pairs * 2)g each) results"
    git push
} else {
    Write-Host "`nDone! To push results back to GitHub, run:" -ForegroundColor Yellow
    Write-Host "  git add $($allOutputs -join ' ')"
    Write-Host "  git commit -m `"Add fast PC v7/v8/v9 vs v0_stage1c $TC results`""
    Write-Host "  git push"
}
