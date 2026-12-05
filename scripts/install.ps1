# FrameGrid Studio - Windows Installer and Updater (100% Pure ASCII)
#
# Usage (PowerShell):
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1 [options]
#   -Root DIR      Install root directory (default: %USERPROFILE%\framegrid-studio)
#   -DataDir DIR   Runtime data directory (default: <Root>\data; existing files are preserved)
#   -RepoDir DIR   Use an existing local repository checkout without cloning or auto-updating
#   -Python EXE    Path to a Python 3.12 executable (if auto-detection fails)
#   -Test          Run the full pytest suite after installation (0 CCU)
#   -Yes           Install missing Python 3.12 or ffmpeg via winget without prompting
#
# What this script does (safe to re-run for updates; runtime data is untouched):
#   1. Clones or fast-forwards akelabs/framegrid-studio (or uses -RepoDir)
#   2. Creates a Python 3.12 virtual environment and installs scripts/requirements.txt
#   3. Verifies full ffmpeg and ffprobe (with libx264 support)
#   4. Creates runtime data directory outside the git working tree and initializes panel_config.json
#   5. Checks Colab CLI auth state and generates start.ps1 and start-panel.cmd
# Zero remote GPU usage (0 CCU). Credentials and tokens are never printed or stored in SQLite.

param(
  [string]$Root = (Join-Path $env:USERPROFILE 'framegrid-studio'),
  [string]$DataDir = '',
  [string]$RepoDir = '',
  [string]$Python = '',
  [switch]$Test,
  [switch]$Yes
)

# Native commands writing to stderr can trigger terminating errors under Stop in PowerShell 5.1.
$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'
$Repo = 'akelabs/framegrid-studio'
$Port = 8710

function Say($m)  { Write-Host ''; Write-Host "== $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "   [OK] $m" }
function Warn($m) { Write-Host "   [WARN] $m" -ForegroundColor Yellow }
function Die($m)  { Write-Host ''; Write-Host "[ERROR] $m" -ForegroundColor Red; exit 1 }
function Has($c)  { [bool](Get-Command $c -ErrorAction SilentlyContinue) }
function Ask($m) {
  if ($Yes) { return $true }
  try { $a = Read-Host "   $m [y/N]" } catch { return $false }
  return ($a -eq 'y' -or $a -eq 'Y')
}
function Full($p) {
  if (-not (Test-Path -LiteralPath $p)) { New-Item -ItemType Directory -Force -Path $p | Out-Null }
  return (Resolve-Path -LiteralPath $p -ErrorAction Stop).ProviderPath.TrimEnd('\')
}
function Git-Run {
  & git @args
  if ($LASTEXITCODE -ne 0) { throw "git $($args -join ' ') failed (exit code $LASTEXITCODE)" }
}
function Is312($exe) {
  if (-not $exe) { return $false }
  try {
    & $exe -c "import sys; sys.exit(0 if sys.version_info[:2]==(3,12) else 1)" 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
  } catch { return $false }
}
function Port-Busy($p) {
  $c = New-Object System.Net.Sockets.TcpClient
  try { $c.Connect('127.0.0.1', $p); return $true } catch { return $false } finally { $c.Close() }
}
function Write-AsciiFile($path, $text) {
  [System.IO.File]::WriteAllText($path, $text, (New-Object System.Text.UTF8Encoding $false))
}
function Refresh-Path {
  $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
}

$Root = Full $Root
$Venv = Join-Path $Root '.venv'
$VenvPy = Join-Path $Venv 'Scripts\python.exe'

# ---------- 1. Source Repository ----------
Say '1/5 Source repository'
if ($RepoDir) {
  $RepoDir = Full $RepoDir
  if (-not (Test-Path (Join-Path $RepoDir 'app\run.py'))) {
    Die "$RepoDir does not contain app\run.py; invalid repository path"
  }
  Ok "Using local repository: $RepoDir (auto-update skipped)"
} elseif ($PSScriptRoot -and (Test-Path (Join-Path (Split-Path $PSScriptRoot -Parent) 'app\run.py'))) {
  $RepoDir = Full (Split-Path $PSScriptRoot -Parent)
  Ok "Using current checkout: $RepoDir"
} else {
  $RepoDir = Join-Path $Root 'repo'
  if (-not (Has 'git')) { Die 'git is required. Install Git for Windows and re-run this script.' }
  if (Test-Path (Join-Path $RepoDir '.git')) {
    $dirty = & git -C $RepoDir status --porcelain --untracked-files=no
    if ($dirty) {
      Die "$RepoDir has local uncommitted changes. Stash or revert them before updating."
    }
    $before = (& git -C $RepoDir rev-parse --short HEAD)
    Git-Run -C $RepoDir fetch -q origin main
    & git -C $RepoDir merge -q --ff-only FETCH_HEAD
    if ($LASTEXITCODE -ne 0) {
      Die "Fast-forward update failed (local history diverged). Remove $RepoDir and re-run."
    }
    $after = (& git -C $RepoDir rev-parse --short HEAD)
    if ($before -eq $after) { Ok "Up to date: $after" } else { Ok "Updated: $before -> $after" }
  } else {
    $tmp = "$RepoDir.tmp"
    if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp }
    & git clone -q "https://github.com/$Repo.git" $tmp
    if ($LASTEXITCODE -ne 0) {
      Die "Failed to clone https://github.com/$Repo.git. Check network access or pass -RepoDir."
    }
    Move-Item -LiteralPath $tmp -Destination $RepoDir -ErrorAction Stop
    Ok "Cloned repository: $RepoDir @ $(& git -C $RepoDir rev-parse --short HEAD)"
  }
}

$App = Join-Path $RepoDir 'app'
$Req = Join-Path $RepoDir 'scripts\requirements.txt'
if (-not (Test-Path $Req)) { $Req = Join-Path $PSScriptRoot 'requirements.txt' }
if (-not (Test-Path $Req)) { Die 'Cannot locate scripts/requirements.txt' }
$m = Select-String -Path (Join-Path $App 'panel\config.py') -Pattern '^DEFAULT_VERSION = "(.*)"' | Select-Object -First 1
$Ver = if ($m) { $m.Matches[0].Groups[1].Value } else { '?' }
Ok "FrameGrid Studio v$Ver"

# ---------- 2. Python 3.12 Virtual Environment ----------
Say '2/5 Python 3.12 virtual environment'
$Py = ''
if ($Python) {
  if (-not (Is312 $Python)) { Die "Specified -Python ($Python) is not Python 3.12" }
  $Py = $Python
}
if (-not $Py -and (Has 'py')) {
  try { $cand = (& py -3.12 -c "import sys; print(sys.executable)" 2>$null) } catch { $cand = '' }
  if ($LASTEXITCODE -eq 0 -and $cand -and (Is312 $cand)) { $Py = $cand.Trim() }
}
if (-not $Py) {
  foreach ($c in @('python3.12', 'python', 'python3')) {
    $cmd = Get-Command $c -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike '*WindowsApps*' -and (Is312 $cmd.Source)) { $Py = $cmd.Source; break }
  }
}
if (-not $Py -and (Has 'uv')) {
  $cand = (& uv python find 3.12 2>$null)
  if ($LASTEXITCODE -eq 0 -and $cand) { $Py = $cand.Trim() }
}
if (-not $Py) {
  if ((Has 'winget') -and (Ask 'Python 3.12 not found. Install via winget?')) {
    & winget install --id Python.Python.3.12 -e --silent --accept-package-agreements --accept-source-agreements
    Refresh-Path
    $cand = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
    if (Is312 $cand) { $Py = $cand }
  }
  if (-not $Py) {
    Die 'Python 3.12 is required. Run: winget install Python.Python.3.12 (or pass -Python <path>).'
  }
}
Ok "Python: $Py"
if ((Test-Path $VenvPy) -and -not (Is312 $VenvPy)) {
  Die "$Venv was not created with Python 3.12. Delete it and re-run."
}
if (-not (Test-Path $VenvPy)) {
  & $Py -m venv $Venv
  if ($LASTEXITCODE -ne 0) { Die 'Failed to create virtual environment' }
  Ok "Created virtualenv: $Venv"
}
if (Port-Busy $Port) {
  Warn "Port $Port is currently in use. Dependencies will install; restart the server to apply updates."
}
& $VenvPy -m pip install -q --disable-pip-version-check -r $Req
if ($LASTEXITCODE -ne 0) { Die 'pip install failed. Check network output above and retry.' }
& $VenvPy -c "import importlib.metadata as m; n=['fastapi','uvicorn','pillow','httpx','google-auth-oauthlib','numpy','pytest','google-colab-cli']; print('   [OK] ' + ', '.join(f'{x} {m.version(x)}' for x in n))"
$Colab = Join-Path $Venv 'Scripts\colab.exe'
if (-not (Test-Path $Colab)) { Die "Expected CLI binary not found after install: $Colab" }

# ---------- 3. FFmpeg ----------
Say '3/5 Full ffmpeg and ffprobe (libx264)'
function Find-FFmpeg {
  $cands = @()
  $g = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
  if ($g) { $cands += $g.Source }
  $cands += (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links\ffmpeg.exe')
  $pk = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages'
  if (Test-Path $pk) {
    $cands += @(Get-ChildItem -Path $pk -Filter ffmpeg.exe -Recurse -ErrorAction SilentlyContinue | Where-Object { $_.FullName -like '*Gyan.FFmpeg*' } | ForEach-Object { $_.FullName })
  }
  foreach ($f in $cands) {
    if (-not $f -or -not (Test-Path $f)) { continue }
    $probe = Join-Path (Split-Path $f) 'ffprobe.exe'
    if (-not (Test-Path $probe)) { continue }
    $enc = (& $f -hide_banner -encoders 2>$null) -join "`n"
    if ($enc -match 'libx264') { return @($f, $probe) }
  }
  return $null
}
$ff = Find-FFmpeg
if (-not $ff -and (Has 'winget') -and (Ask 'Full ffmpeg (libx264) not found. Install Gyan.FFmpeg via winget?')) {
  & winget install --id Gyan.FFmpeg -e --silent --accept-package-agreements --accept-source-agreements
  Refresh-Path
  $ff = Find-FFmpeg
}
if (-not $ff) {
  Die 'Full ffmpeg/ffprobe with libx264 is required. Install via: winget install Gyan.FFmpeg (or re-run with -Yes).'
}
$FFmpeg = $ff[0]; $FFprobe = $ff[1]
Ok "$((& $FFmpeg -hide_banner -version | Select-Object -First 1)) ($FFmpeg)"

# ---------- 4. Runtime Data Directory & Config ----------
Say '4/5 Runtime data directory'
if (-not $DataDir) { $DataDir = Join-Path $Root 'data' }
$DataDir = Full $DataDir
if (($DataDir + '\').StartsWith($RepoDir + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
  Warn "DataDir ($DataDir) is inside the repository directory. Keep it gitignored or move outside."
}
$Cfg = Join-Path $DataDir 'panel_config.json'
if (Test-Path $Cfg) {
  Ok "Preserving existing panel_config.json: $Cfg"
  & $VenvPy -c "import json,sys; c=json.load(open(sys.argv[1],encoding='utf-8-sig')); print('   Configured keys: ' + (', '.join(sorted(c)) or '(empty)')); x=c.get('colab_exe'); print(f'   [WARN] Configured colab_exe is {x}, different from {sys.argv[2]}' if x and x!=sys.argv[2] else '', end='')" $Cfg $Colab
  Write-Host ''
} else {
  & $VenvPy -c "import json,os,socket,sys; p=sys.argv[1]; c={'colab_exe':sys.argv[2],'ffmpeg_exe':sys.argv[3],'ffprobe_exe':sys.argv[4],'host_alias':socket.gethostname()}; t=p+'.tmp'; f=open(t,'w',encoding='utf-8'); json.dump(c,f,ensure_ascii=False,indent=2); f.close(); os.replace(t,p)" $Cfg $Colab $FFmpeg $FFprobe
  if ($LASTEXITCODE -ne 0) { Die 'Failed to write panel_config.json' }
  Ok "Created panel_config.json: $Cfg"
}
if (Test-Path (Join-Path $DataDir 'panel.db')) {
  Ok 'Preserving existing panel.db (tasks, canvas, and compute ledger kept intact)'
} else {
  Ok 'Database panel.db will be initialized on first launch'
}

# ---------- 5. Colab Auth, Optional Tests & Launchers ----------
Say '5/5 Colab auth check and launch scripts'
try {
  $sac = (Get-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy' -Name VerifiedAndReputablePolicyState -ErrorAction Stop).VerifiedAndReputablePolicyState
  if ($sac -eq 1) {
    Warn 'Windows Smart App Control is enabled and may block colab.exe (WinError 4551). Check Windows Security settings.'
  }
} catch { }
$cvOut = @(& $Colab version 2>$null); $cvRc = $LASTEXITCODE; $cv = if ($cvOut) { "$($cvOut[0])".Trim() } else { '' }
if ($cvRc -ne 0) {
  Warn "colab.exe check failed (may be blocked by OS policy): $Colab"
} else {
  Ok $cv
}
$Token = Join-Path $env:USERPROFILE '.config\colab-cli\token.json'
$Login = (Test-Path $Token) -and ((Get-Item $Token).Length -gt 0)
if ($Login) {
  Ok 'Colab CLI token detected (contents are never read by this script)'
} else {
  Warn 'Colab CLI is not signed in yet. Mock demo mode works immediately; for real GPU mode run once (0 CCU):'
  Write-Host "      & `"$Colab`" sessions"
}

if ($Test) {
  Write-Host '   Running full pytest suite (0 CCU)...'
  $TLog = Join-Path $Root 'last-test.log'
  $env:PYTHONDONTWRITEBYTECODE = '1'
  Push-Location $App
  try {
    & $VenvPy -m pytest -q tests -p no:cacheprovider *> $TLog
    $rc = $LASTEXITCODE
  } finally { Pop-Location }
  if ($rc -eq 0) {
    Ok "Tests: $(Get-Content $TLog -Tail 1)"
  } else {
    Get-Content $TLog -Tail 15
    Die "Test suite failed (full log: $TLog)."
  }
}

$StartPs1 = Join-Path $Root 'start.ps1'
$tpl = @'
# FrameGrid Studio Launcher (generated by scripts/install.ps1)
#   Double-click start-panel.cmd, or run in PowerShell:
#   powershell -ExecutionPolicy Bypass -File start.ps1          Auto mode (real if authenticated, else mock)
#   powershell -ExecutionPolicy Bypass -File start.ps1 -Mock    Mock demo mode (0 CCU, rich sample data)
#   powershell -ExecutionPolicy Bypass -File start.ps1 -Real    Force real Colab GPU mode
param([switch]$Mock, [switch]$Real, [int]$Port = __PORT__, [switch]$NoBrowser)
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONDONTWRITEBYTECODE = '1'
if (-not $env:COLAB_EXE) { $env:COLAB_EXE = '__COLAB_Q__' }
$Mode = 'auto'
if ($Mock) { $Mode = 'mock' } elseif ($Real) { $Mode = 'real' }
$c = New-Object System.Net.Sockets.TcpClient
$busy = $false
try { $c.Connect('127.0.0.1', $Port); $busy = $true } catch { } finally { $c.Close() }
if ($busy) {
  Write-Host "Port $Port is already in use: open http://127.0.0.1:$Port/ or pass -Port 8719" -ForegroundColor Yellow
  if (-not $NoBrowser) { Start-Process "http://127.0.0.1:$Port/" }
  exit 1
}
$token = Join-Path $env:USERPROFILE '.config\colab-cli\token.json'
if ($Mode -eq 'auto' -and -not ((Test-Path $token) -and ((Get-Item $token).Length -gt 0))) {
  $Mode = 'mock'
  Write-Host 'Colab CLI is not signed in; starting in mock demo mode (0 CCU).' -ForegroundColor Yellow
}
Write-Host "FrameGrid Studio: http://127.0.0.1:$Port/   mode=$Mode   (loopback only; close window to stop)"
if (-not $NoBrowser) {
  Start-Process powershell -WindowStyle Hidden -ArgumentList @('-NoProfile', '-Command', "Start-Sleep -Seconds 3; Start-Process 'http://127.0.0.1:$Port/'")
}
Set-Location -LiteralPath '__APP__'
& '__VENVPY__' '__RUNPY__' --data-dir '__DATA__' --port $Port --mode $Mode
exit $LASTEXITCODE
'@
$q = { param($s) $s.Replace("'", "''") }
$body = $tpl.Replace('__PORT__', "$Port").Replace('__COLAB_Q__', (& $q $Colab)).Replace('__APP__', (& $q $App)).Replace('__VENVPY__', (& $q $VenvPy)).Replace('__RUNPY__', (& $q (Join-Path $App 'run.py'))).Replace('__DATA__', (& $q $DataDir))
Write-AsciiFile $StartPs1 $body
$Cmd = Join-Path $Root 'start-panel.cmd'
Write-AsciiFile $Cmd "@echo off`r`npowershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0start.ps1`" %*`r`n"
Ok "Launchers created: $StartPs1 and $Cmd"

Say "Ready: FrameGrid Studio v$Ver"
Write-Host "   Try interactive mock demo (0 CCU): & `"$StartPs1`" -Mock"
if ($Login) {
  Write-Host "   Start workbench:                   Double-click $Cmd"
} else {
  Write-Host "   Start real GPU workflow:           Sign in with Colab CLI above, then run $Cmd"
}
Write-Host '   Update later:                      Re-run scripts\install.ps1 (runtime data is preserved)'
