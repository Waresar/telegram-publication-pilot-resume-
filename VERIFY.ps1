$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

function Find-Python {
    $python = Get-Command python -ErrorAction SilentlyContinue
    if ($null -ne $python) {
        return [PSCustomObject]@{ File = $python.Source; Prefix = @() }
    }

    $launcher = Get-Command py -ErrorAction SilentlyContinue
    if ($null -ne $launcher) {
        return [PSCustomObject]@{ File = $launcher.Source; Prefix = @("-3") }
    }

    $codexPython = Join-Path $env:USERPROFILE ".cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
    if (Test-Path -LiteralPath $codexPython -PathType Leaf) {
        return [PSCustomObject]@{ File = $codexPython; Prefix = @() }
    }

    throw "Python 3.10+ not found. Install Python, reopen PowerShell, and run this script again."
}

function Invoke-Python {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$Arguments,
        [switch]$Capture
    )

    $allArguments = @($script:Python.Prefix) + $Arguments
    if ($Capture) {
        $result = & $script:Python.File @allArguments | Out-String
        if ($LASTEXITCODE -ne 0) {
            throw "Python command failed with exit code $LASTEXITCODE."
        }
        return $result
    }

    & $script:Python.File @allArguments
    if ($LASTEXITCODE -ne 0) {
        throw "Python command failed with exit code $LASTEXITCODE."
    }
}

function Assert-VerificationDirectory {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,
        [Parameter(Mandatory = $true)]
        [string]$TemporaryRoot
    )

    $safeRoot = [System.IO.Path]::GetFullPath($TemporaryRoot)
    $separator = [System.IO.Path]::DirectorySeparatorChar.ToString()
    if (-not $safeRoot.EndsWith($separator)) {
        $safeRoot += $separator
    }

    $candidate = [System.IO.Path]::GetFullPath($Path)
    $leaf = Split-Path -Path $candidate -Leaf
    if (
        -not $candidate.StartsWith($safeRoot, [System.StringComparison]::OrdinalIgnoreCase) -or
        $leaf -notmatch '^telegram-publication-pilot-[0-9a-f]{32}$'
    ) {
        throw "Refusing to use an unsafe verification directory: $candidate"
    }

    return $candidate
}

$script:Python = Find-Python
Write-Host "Python:" $script:Python.File
$temporaryDirectory = $null
$finalState = $null

try {
    Write-Host ""
    Write-Host "[1/2] Running automated tests..."
    Invoke-Python -Arguments @("-B", "-m", "unittest", "discover", "-s", "tests", "-v")

    Write-Host ""
    Write-Host "[2/2] Running local end-to-end dry-run..."
    $temporaryRoot = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
    $temporaryDirectory = Assert-VerificationDirectory -TemporaryRoot $temporaryRoot -Path (
        Join-Path $temporaryRoot ("telegram-publication-pilot-" + [guid]::NewGuid().ToString("N"))
    )

    New-Item -ItemType Directory -Path $temporaryDirectory | Out-Null
    $database = Join-Path $temporaryDirectory "pilot.db"

    Invoke-Python -Arguments @("-B", "-m", "pilot", "--db", $database, "init-db") | Out-Null
    $postJson = Invoke-Python -Capture -Arguments @(
        "-B", "-m", "pilot", "--db", $database, "create-post",
        "--chat-id", "@demo_channel",
        "--text", "Local verification message",
        "--idempotency-key", "draft-local-001"
    )
    $post = $postJson | ConvertFrom-Json
    $postId = $post.post.id

    Invoke-Python -Arguments @(
        "-B", "-m", "pilot", "--db", $database, "approve",
        "--post-id", $postId,
        "--actor", "demo-reviewer",
        "--idempotency-key", "approval-local-001"
    ) | Out-Null

    $workerJson = Invoke-Python -Capture -Arguments @(
        "-B", "-m", "pilot", "--db", $database, "worker", "--once", "--transport", "dry-run"
    )
    $worker = $workerJson | ConvertFrom-Json
    $finalJson = Invoke-Python -Capture -Arguments @(
        "-B", "-m", "pilot", "--db", $database, "show-post", "--post-id", $postId
    )
    $final = $finalJson | ConvertFrom-Json

    if ($worker.outcome -ne "succeeded" -or $final.post.status -ne "delivered") {
        throw "Dry-run did not reach the expected delivered state."
    }

    $finalState = $final.post.status
}
finally {
    if ($null -ne $temporaryDirectory -and (Test-Path -LiteralPath $temporaryDirectory -PathType Container)) {
        $temporaryDirectory = Assert-VerificationDirectory `
            -TemporaryRoot ([System.IO.Path]::GetTempPath()) `
            -Path $temporaryDirectory
        Remove-Item -LiteralPath $temporaryDirectory -Recurse -Force
    }
}

Write-Host ""
Write-Host "VERIFICATION PASSED" -ForegroundColor Green
Write-Host "Tests: 11 expected; dry-run state:" $finalState
Write-Host "Temporary verification data was removed."
Write-Host "No network request or real Telegram delivery was performed."
