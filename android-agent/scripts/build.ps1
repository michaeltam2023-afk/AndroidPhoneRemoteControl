[CmdletBinding()]
param(
    [ValidateSet('Debug', 'Release')]
    [string]$Variant = 'Debug',

    [switch]$Clean,

    [switch]$Offline,

    [string]$ConfigPath = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$scriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
$agentRoot = (Resolve-Path (Join-Path $scriptDirectory '..')).Path
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $agentRoot 'build.local.psd1'
}
elseif (-not [System.IO.Path]::IsPathRooted($ConfigPath)) {
    $ConfigPath = Join-Path $agentRoot $ConfigPath
}

$localConfig = @{}
if (Test-Path -LiteralPath $ConfigPath -PathType Leaf) {
    $localConfig = Import-PowerShellDataFile -LiteralPath $ConfigPath
    Write-Host "Using local build config: $ConfigPath"
}
else {
    Write-Host 'No local build config found; using environment variables.'
}

function Get-PreferredSetting {
    param([string[]]$Names)

    foreach ($name in $Names) {
        if ($localConfig.ContainsKey($name)) {
            $configuredValue = [string]$localConfig[$name]
            if (-not [string]::IsNullOrWhiteSpace($configuredValue)) {
                return $configuredValue.Trim()
            }
        }
    }

    foreach ($name in $Names) {
        $environmentValue = [Environment]::GetEnvironmentVariable($name)
        if (-not [string]::IsNullOrWhiteSpace($environmentValue)) {
            return $environmentValue.Trim()
        }
    }

    return $null
}

function Assert-FileExists {
    param([string]$Path, [string]$Description)

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "$Description is missing: $Path"
    }
}

$javaHome = Get-PreferredSetting -Names @('JAVA_HOME')
if ([string]::IsNullOrWhiteSpace($javaHome)) {
    throw 'JAVA_HOME is not set. Set it in the environment or copy build.local.psd1.example to build.local.psd1.'
}

$androidSdkRoot = Get-PreferredSetting -Names @('ANDROID_SDK_ROOT', 'ANDROID_HOME')
if ([string]::IsNullOrWhiteSpace($androidSdkRoot)) {
    throw 'ANDROID_SDK_ROOT or ANDROID_HOME is not set. Set one in the environment or configure build.local.psd1.'
}

$javaHome = [System.IO.Path]::GetFullPath($javaHome)
$androidSdkRoot = [System.IO.Path]::GetFullPath($androidSdkRoot)
$runningOnWindows = $env:OS -eq 'Windows_NT'
$javaName = if ($runningOnWindows) { 'java.exe' } else { 'java' }
$javaExecutable = Join-Path $javaHome (Join-Path 'bin' $javaName)
Assert-FileExists -Path $javaExecutable -Description 'JDK 17 java executable'
$platformDirectory = Join-Path $androidSdkRoot 'platforms'
$api37Jar = Get-ChildItem -LiteralPath $platformDirectory -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^android-37(?:\.\d+)?$' } |
    ForEach-Object { Join-Path $_.FullName 'android.jar' } |
    Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } |
    Select-Object -First 1
if ($null -eq $api37Jar) {
    throw "Android SDK Platform 37 android.jar is missing: $platformDirectory"
}

$env:JAVA_HOME = $javaHome
$env:ANDROID_SDK_ROOT = $androidSdkRoot
$env:ANDROID_HOME = $androidSdkRoot
$env:Path = "$(Join-Path $javaHome 'bin')$([System.IO.Path]::PathSeparator)$env:Path"

$wrapperName = if ($runningOnWindows) { 'gradlew.bat' } else { 'gradlew' }
$wrapper = Join-Path $agentRoot $wrapperName
Assert-FileExists -Path $wrapper -Description 'Gradle Wrapper'
if (-not $runningOnWindows) {
    & chmod +x $wrapper
    if ($LASTEXITCODE -ne 0) {
        throw 'Unable to mark the Gradle Wrapper as executable.'
    }
}

$gradleArguments = [System.Collections.Generic.List[string]]::new()
if ($Clean) {
    $gradleArguments.Add('clean')
}
$gradleArguments.Add("assemble$Variant")
$gradleArguments.Add('--no-daemon')
if ($Offline) {
    $gradleArguments.Add('--offline')
}

$proxyHost = Get-PreferredSetting -Names @('GRADLE_PROXY_HOST')
$proxyPort = Get-PreferredSetting -Names @('GRADLE_PROXY_PORT')
if (($null -eq $proxyHost) -xor ($null -eq $proxyPort)) {
    throw 'GRADLE_PROXY_HOST and GRADLE_PROXY_PORT must be configured together.'
}
if ($null -ne $proxyHost) {
    $gradleArguments.Add("-Dhttp.proxyHost=$proxyHost")
    $gradleArguments.Add("-Dhttp.proxyPort=$proxyPort")
    $gradleArguments.Add("-Dhttps.proxyHost=$proxyHost")
    $gradleArguments.Add("-Dhttps.proxyPort=$proxyPort")
}

Write-Host "JAVA_HOME=$javaHome"
Write-Host "ANDROID_SDK_ROOT=$androidSdkRoot"
Write-Host "Running: $wrapper $($gradleArguments -join ' ')"
Push-Location $agentRoot
try {
    & $wrapper @gradleArguments
    if ($LASTEXITCODE -ne 0) {
        throw "Gradle build failed with exit code: $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

$variantDirectory = $Variant.ToLowerInvariant()
$apkOutputDirectory = Join-Path $agentRoot "app/build/outputs/apk/$variantDirectory"
$apkCandidates = if ($Variant -eq 'Release') {
    @('app-release.apk', 'app-release-unsigned.apk')
}
else {
    @('app-debug.apk')
}
$apk = $apkCandidates |
    ForEach-Object { Join-Path $apkOutputDirectory $_ } |
    Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } |
    Select-Object -First 1
if ($null -eq $apk) {
    throw "$Variant APK is missing: $apkOutputDirectory"
}
$apkInfo = Get-Item -LiteralPath $apk
Write-Host "Build succeeded: $($apkInfo.FullName) ($($apkInfo.Length) bytes)"
