param(
    [ValidateRange(1, 256)]
    [int]$Jobs = [Math]::Max(1, [Environment]::ProcessorCount),

    [Alias("T")]
    [ValidateSet("all", "host", "remote")]
    [string]$Target = "all",

    [Alias("D")]
    [switch]$Debug,

    [switch]$Clean
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$clientRoot = $PSScriptRoot
$projectRoot = Split-Path -Parent $clientRoot
$python = Join-Path $projectRoot ".venv\Scripts\python.exe"
$outputDir = Join-Path $clientRoot "build_console"
$releaseDir = Join-Path $clientRoot "Mini-KVM-Client"
$iconFile = Join-Path $clientRoot "icons\icon.ico"
$nativeRendererSource = Join-Path $clientRoot "native\d3d11_video_renderer.cpp"
$nativeRendererDll = Join-Path $clientRoot "native\d3d11_video_renderer.dll"
$nuitkaPackageConfig = Join-Path $clientRoot "nuitka-package.config.yml"
$dataDir = Join-Path $clientRoot "Data"
$translationFiles = @(
    (Join-Path $clientRoot "trans_cn.qm"),
    (Join-Path $clientRoot "qtbase_cn.qm")
)

function Write-BuildOutput {
    param([AllowEmptyString()][string]$Message)

    $line = "[{0:HH:mm:ss}] {1}" -f (Get-Date), $Message
    Write-Host $line
}

function Invoke-Nuitka {
    param([string[]]$Arguments)

    Write-BuildOutput "Running: $python -m nuitka $($Arguments -join ' ')"
    & $python -m nuitka @Arguments
    return $LASTEXITCODE
}

function Build-D3D11Renderer {
    $compiler = Get-Command "g++.exe" -ErrorAction SilentlyContinue
    if ($null -eq $compiler) {
        $nuitkaCompilerRoot = Join-Path $env:LOCALAPPDATA "Nuitka\Nuitka\Cache\downloads\gcc"
        if (Test-Path -LiteralPath $nuitkaCompilerRoot) {
            $compiler = Get-ChildItem -LiteralPath $nuitkaCompilerRoot -Recurse -Filter "g++.exe" |
                Sort-Object FullName -Descending |
                Select-Object -First 1
        }
    }
    if ($null -eq $compiler) {
        if (Test-Path -LiteralPath $nativeRendererDll) {
            Write-BuildOutput "C++ compiler unavailable; using existing D3D11 renderer"
            return
        }
        throw "A MinGW g++.exe is required to build the D3D11 remote renderer. Run one Nuitka build to install its compiler cache."
    }
    if (
        (Test-Path -LiteralPath $nativeRendererDll) -and
        (Get-Item -LiteralPath $nativeRendererDll).LastWriteTimeUtc -ge
            (Get-Item -LiteralPath $nativeRendererSource).LastWriteTimeUtc
    ) {
        Write-BuildOutput "D3D11 renderer is up to date"
        return
    }
    Write-BuildOutput "Building native D3D11 renderer"
    $compilerPath = if ($compiler.PSObject.Properties.Name -contains "Source") {
        $compiler.Source
    } else {
        $compiler.FullName
    }
    & $compilerPath @(
        "-std=c++17"
        "-O2"
        "-shared"
        "-static"
        "-o"
        $nativeRendererDll
        $nativeRendererSource
        "-ld3d11"
        "-ldxgi"
    )
    if ($LASTEXITCODE -ne 0) {
        throw "D3D11 renderer build failed with exit code $LASTEXITCODE"
    }
}

Write-BuildOutput "Build started"
$locationPushed = $false
$buildHost = $Target -in @("all", "host")
$buildRemote = $Target -in @("all", "remote")
$debugBuild = $Debug.IsPresent
$compileMode = if ($debugBuild) { "--mode=standalone" } else { "--mode=onefile" }
$consoleMode = if ($debugBuild) {
    "--windows-console-mode=force"
} else {
    "--windows-console-mode=disable"
}

try {
    Write-BuildOutput "Checking Python environment"
    if (-not (Test-Path -LiteralPath $python)) {
        throw "Python environment not found: $python"
    }

    $requiredPaths = @($iconFile, $dataDir) + $translationFiles
    if ($buildRemote) {
        $requiredPaths += $nativeRendererSource
        $requiredPaths += $nuitkaPackageConfig
    }
    foreach ($path in $requiredPaths) {
        if (-not (Test-Path -LiteralPath $path)) {
            throw "Required build asset not found: $path"
        }
    }

    Write-BuildOutput "Checking Nuitka installation"
    & $python -c "import nuitka; print('Nuitka module available')"
    if ($LASTEXITCODE -ne 0) {
        throw "Nuitka is not installed in .venv. Run: $python -m pip install Nuitka"
    }

    $hookExtension = Get-ChildItem -LiteralPath (Join-Path $projectRoot ".venv\Lib\site-packages\pyWinhook") -Filter "_cpyHook*.pyd" |
        Select-Object -First 1
    if ($null -eq $hookExtension) {
        throw "The pyWinhook native extension was not found in .venv."
    }

    Push-Location $clientRoot
    $locationPushed = $true
    $nuitkaArgs = @(
        $consoleMode
        "--show-progress"
        $compileMode
        "--enable-plugin=pyside6"
        "--experimental=force-dependencies-pefile"
        "--assume-yes-for-downloads"
        "--output-dir=$outputDir"
        "--windows-icon-from-ico=$iconFile"
        "--jobs=$Jobs"
        ".\Mini-KVM.py"
        "--include-data-dir=.\icons=icons"
        "--include-data-dir=.\Data=Data"
        "--include-data-files=$($hookExtension.FullName)=$($hookExtension.Name)"
        "--include-data-files=trans_cn.qm=trans_cn.qm"
        "--include-data-files=qtbase_cn.qm=qtbase_cn.qm"
        "--include-qt-plugins=multimedia"
        "--include-qt-plugins=imageformats"
        "--no-prefer-source-code"
        "--include-module=av.utils"
        "--noinclude-qt-plugins=iconengines"
        "--noinclude-qt-translations"
        "--noinclude-dlls=libQt6Charts*"
        "--noinclude-dlls=libQt6Quick3D*"
        "--noinclude-dlls=libQt6Sensors*"
        "--noinclude-dlls=libQt6Test*"
        "--noinclude-dlls=libQt6WebEngine*"
        "--noinclude-dlls=qt6web*"
        "--noinclude-dlls=qt6pdf*"
    )
    if ($debugBuild) {
        $nuitkaArgs += "--lto=no"
    }
    if ($Clean) {
        $nuitkaArgs += "--remove-output"
    }

    if ($buildHost) {
        $nuitkaExitCode = Invoke-Nuitka $nuitkaArgs

        if ($nuitkaExitCode -ne 0) {
            throw "Nuitka build failed with exit code $nuitkaExitCode"
        }

        if ($debugBuild) {
            $debugFile = Join-Path $outputDir "Mini-KVM.dist\Mini-KVM.exe"
            Write-BuildOutput "Debug Host build succeeded: $debugFile"
        } else {
            New-Item -ItemType Directory -Force -Path $releaseDir | Out-Null
            $releaseFile = Join-Path $releaseDir "Mini-KVM-Host.exe"
            if (Test-Path -LiteralPath $releaseFile) {
                Remove-Item -LiteralPath $releaseFile -Force
            }
            Move-Item -LiteralPath (Join-Path $outputDir "Mini-KVM.exe") -Destination $releaseFile
            Write-BuildOutput "Build succeeded: $releaseFile"
        }
    }

    $remoteNuitkaArgs = @(
        $consoleMode
        "--show-progress"
        $compileMode
        "--enable-plugin=pyside6"
        "--assume-yes-for-downloads"
        "--output-dir=$outputDir"
        "--windows-icon-from-ico=$iconFile"
        "--jobs=$Jobs"
        ".\Mini-KVM-Remote.py"
        "--include-data-dir=.\icons=icons"
        "--include-data-dir=.\Data=Data"
        "--include-data-files=$($hookExtension.FullName)=$($hookExtension.Name)"
        "--include-data-files=trans_cn.qm=trans_cn.qm"
        "--include-data-files=qtbase_cn.qm=qtbase_cn.qm"
        "--user-package-configuration-file=$nuitkaPackageConfig"
        "--include-qt-plugins=imageformats"
        "--include-qt-plugins=multimedia"
        "--no-prefer-source-code"
        "--include-module=av.utils"
        "--noinclude-qt-plugins=iconengines"
        "--noinclude-qt-translations"
        "--noinclude-dlls=libQt6Charts*"
        "--noinclude-dlls=libQt6Quick3D*"
        "--noinclude-dlls=libQt6Sensors*"
        "--noinclude-dlls=libQt6Test*"
        "--noinclude-dlls=qt6web*"
        "--noinclude-dlls=qt6pdf*"
    )
    if ($debugBuild) {
        $remoteNuitkaArgs += "--lto=no"
    }
    if ($Clean) {
        $remoteNuitkaArgs += "--remove-output"
    }
    if ($buildRemote) {
        Build-D3D11Renderer
        $remoteNuitkaExitCode = Invoke-Nuitka $remoteNuitkaArgs
        if ($remoteNuitkaExitCode -ne 0) {
            throw "Remote client build failed with exit code $remoteNuitkaExitCode"
        }
        if ($debugBuild) {
            $debugRemoteFile = Join-Path $outputDir "Mini-KVM-Remote.dist\Mini-KVM-Remote.exe"
            Write-BuildOutput "Debug Remote build succeeded: $debugRemoteFile"
        } else {
            New-Item -ItemType Directory -Force -Path $releaseDir | Out-Null
            $remoteReleaseFile = Join-Path $releaseDir "Mini-KVM-Remote.exe"
            if (Test-Path -LiteralPath $remoteReleaseFile) {
                Remove-Item -LiteralPath $remoteReleaseFile -Force
            }
            Move-Item -LiteralPath (Join-Path $outputDir "Mini-KVM-Remote.exe") -Destination $remoteReleaseFile
            Write-BuildOutput "Build succeeded: $remoteReleaseFile"
        }
    }
}
catch {
    Write-BuildOutput "ERROR: $($_.Exception.Message)"
    exit 1
}
finally {
    if ($locationPushed) {
        Pop-Location
    }
}
