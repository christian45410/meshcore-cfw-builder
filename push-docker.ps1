param(
    [Parameter(Mandatory = $true)]
    # [ValidatePattern('^[a-z0-9]+(?:[._-][a-z0-9]+)*/[a-z0-9]+(?:[._-][a-z0-9]+)*$')]
    # [string]$repo = 'christian45410/meshcore-cfw-builder',

    [ValidatePattern('^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$')]
    [string]$tag = 'latest',

    [switch]$SkipLogin
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repo = 'christian45410/meshcore-cfw-builder'
$image = "${repo}:${tag}"


if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Docker CLI was not found. Install Docker Desktop and ensure docker is on PATH.'
}

$ErrorActionPreference = 'Continue'
try {
    & docker info 2>&1 | Out-Null
    $dockerStatus = $LASTEXITCODE
} finally {
    $ErrorActionPreference = 'Stop'
}
if ($dockerStatus -ne 0) {
    throw 'Cannot connect to Docker. Start Docker Desktop, wait for the Linux engine to finish starting, then try again. If it is already running, check your Docker context and permissions.'
}

if (-not $SkipLogin) {
    & docker login
    if ($LASTEXITCODE -ne 0) {
        throw 'Docker Hub login failed.'
    }
}

$dockerfile = Join-Path -Path $PSScriptRoot -ChildPath 'Dockerfile'
& docker build --file $dockerfile --tag $image $PSScriptRoot
if ($LASTEXITCODE -ne 0) {
    throw "Docker image build failed for $image."
}

& docker push $image
if ($LASTEXITCODE -ne 0) {
    throw "Docker image push failed for $image."
}

Write-Host "Pushed $image to Docker Hub."
