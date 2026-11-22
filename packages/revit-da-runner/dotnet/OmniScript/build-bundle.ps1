$ErrorActionPreference = "Stop"

$projectDir = $PSScriptRoot
$pkgDir = Split-Path -Parent (Split-Path -Parent $projectDir)
$distDir = Join-Path $pkgDir "revit_da_runner\data"
$cacheDir = Join-Path $projectDir "obj\python-cache"
$stagingDir = Join-Path $projectDir "obj\bundle-staging"
$bundleRoot = Join-Path $stagingDir "OmniScript.bundle"
$contentsDir = Join-Path $bundleRoot "Contents"
$pythonDestDir = Join-Path $contentsDir "python"

$pythonVersion = "3.12.9"
$pythonZipName = "python-$pythonVersion-embed-amd64.zip"
$pythonUrl = "https://www.python.org/ftp/python/$pythonVersion/$pythonZipName"
$cachedPythonZip = Join-Path $cacheDir $pythonZipName

Write-Host "1. Building OmniScript C# project (Release)..." -ForegroundColor Cyan
dotnet build "$projectDir\OmniScript.csproj" -c Release

Write-Host "2. Preparing embedded Python $pythonVersion runtime..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null
if (-not (Test-Path $cachedPythonZip)) {
    Write-Host "   Downloading $pythonUrl ..."
    Invoke-WebRequest -Uri $pythonUrl -OutFile $cachedPythonZip
}

Write-Host "3. Staging OmniScript.bundle directory structure..." -ForegroundColor Cyan
if (Test-Path $stagingDir) {
    Remove-Item -Recurse -Force $stagingDir
}
New-Item -ItemType Directory -Force -Path $contentsDir | Out-Null
New-Item -ItemType Directory -Force -Path $pythonDestDir | Out-Null

# Copy PackageContents.xml to OmniScript.bundle/
Copy-Item -Path (Join-Path $projectDir "PackageContents.xml") -Destination (Join-Path $bundleRoot "PackageContents.xml")

# Copy compiled DLLs and .addin to OmniScript.bundle/Contents/ (excluding debug .pdb files)
$binDir = Join-Path $projectDir "bin\Release"
Copy-Item -Path "$binDir\*" -Destination $contentsDir -Recurse -Exclude "*.pdb"

# Extract embedded Python into OmniScript.bundle/Contents/python/
Expand-Archive -Path $cachedPythonZip -DestinationPath $pythonDestDir -Force

# Create Lib/site-packages and enable 'import site' in python312._pth
$sitePackagesDir = Join-Path $pythonDestDir "Lib\site-packages"
New-Item -ItemType Directory -Force -Path $sitePackagesDir | Out-Null

$pthFile = Join-Path $pythonDestDir "python312._pth"
if (Test-Path $pthFile) {
    $pthContent = @(
        "python312.zip",
        ".",
        "Lib\site-packages",
        "import site"
    ) -join "`r`n"
    Set-Content -Path $pthFile -Value $pthContent -Encoding ASCII
}

Write-Host "4. Creating AppBundle zip archive..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $distDir | Out-Null
$zipPath = Join-Path $distDir "OmniScript.bundle.zip"
if (Test-Path $zipPath) {
    Remove-Item -Force $zipPath
}

Compress-Archive -Path $bundleRoot -DestinationPath $zipPath -Force

$zipInfo = Get-Item $zipPath
$sizeMb = [math]::Round($zipInfo.Length / 1MB, 2)
Write-Host "Successfully built AppBundle: $zipPath ($sizeMb MB)" -ForegroundColor Green

