# Builds PC-Waker.apk without Gradle or Android Studio: aapt2 -> javac -> d8 -> zipalign -> apksigner.
# Needs JDK 17 and the Android SDK packages "platforms;android-35" and "build-tools;35.0.1".
# The signing key (release.keystore + keystore.pass) is created on first run. Keep it: Android only
# installs an update over the old app when both are signed with the same key.
# -Release 1.2.0 builds that version and publishes it as GitHub release v1.2.0 (needs gh, logged in as the repo owner).
#   The app checks the latest release on every start and offers the update in a small banner.
#   It also copies the APK to the Pi, for old builds (before 1.1.0) that still look for updates there.
param([string]$Release)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$sdk = if ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { "$env:LOCALAPPDATA\Android\Sdk" }
$bt = "$sdk\build-tools\35.0.1"
$jar = "$sdk\platforms\android-35\android.jar"
$jdk = 'C:\Program Files\Eclipse Adoptium\jdk-17.0.7.7-hotspot'
$env:JAVA_HOME = $jdk
$env:PATH = "$jdk\bin;$env:PATH"
$out = Join-Path $here 'build'
# Always increases (yyMMddHH plus one digit for the 6-minute slot), so each build installs as an update.
$now = Get-Date
$versionCode = [int](Get-Date $now -Format 'yyMMddHH') * 10 + [int][Math]::Floor($now.Minute / 6)
$versionName = if ($Release) { $Release } else { '1.0.' + (Get-Date -Format 'yyMMdd.HHmm') }
if ($Release -and $Release -notmatch '^\d+\.\d+\.\d+$') { throw "-Release wants a version like 1.2.0" }

function Run($exe, [string[]]$argv) {
    & $exe @argv
    if ($LASTEXITCODE -ne 0) { throw "$([IO.Path]::GetFileName($exe)) failed with exit code $LASTEXITCODE" }
}

if (Test-Path $out) { Remove-Item $out -Recurse -Force }
New-Item -ItemType Directory -Force "$out\gen", "$out\classes", "$out\dex" | Out-Null

# 1. resources + manifest
Run "$bt\aapt2.exe" @('compile', '--dir', "$here\res", '-o', "$out\res.zip")
Run "$bt\aapt2.exe" @('link', '-o', "$out\base.apk", '-I', $jar, '--manifest', "$here\AndroidManifest.xml",
    '--java', "$out\gen", '--min-sdk-version', '26', '--target-sdk-version', '35',
    '--version-code', "$versionCode", '--version-name', $versionName, "$out\res.zip")

# 2. Java -> classes -> dex
# Options and sources go through an argument file: no quoting trouble with spaces in paths.
# core-lambda-stubs.jar supplies LambdaMetafactory, which android.jar lacks (same trick as the Android Gradle plugin).
$argLines = @('-source', '8', '-target', '8', '-bootclasspath', "$jar;$bt\core-lambda-stubs.jar", '-Xlint:-options', '-encoding', 'UTF-8',
    '-d', "$out\classes") + @(Get-ChildItem "$here\src", "$out\gen" -Recurse -Filter *.java | ForEach-Object FullName)
[IO.File]::WriteAllLines("$out\javac.args", @($argLines | ForEach-Object { '"' + ($_ -replace '\\', '/') + '"' }))
Run "$jdk\bin\javac.exe" @("@$out\javac.args")
$classes = @(Get-ChildItem "$out\classes" -Recurse -Filter *.class | ForEach-Object FullName)
Run "$bt\d8.bat" (@('--release', '--lib', $jar, '--min-api', '26', '--output', "$out\dex") + $classes)

# 3. add classes.dex, align, sign
Copy-Item "$out\base.apk" "$out\unaligned.apk"
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [IO.Compression.ZipFile]::Open("$out\unaligned.apk", 'Update')
[void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, "$out\dex\classes.dex", 'classes.dex')
$zip.Dispose()
Run "$bt\zipalign.exe" @('-p', '-f', '4', "$out\unaligned.apk", "$out\aligned.apk")

$ks = Join-Path $here 'release.keystore'
$passFile = Join-Path $here 'keystore.pass'
if (-not (Test-Path $ks)) {
    $pass = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ })
    [IO.File]::WriteAllText($passFile, $pass)
    Run "$jdk\bin\keytool.exe" @('-genkeypair', '-keystore', $ks, '-alias', 'pcwaker', '-keyalg', 'RSA', '-keysize', '3072',
        '-validity', '10000', '-storepass', $pass, '-keypass', $pass, '-dname', 'CN=PC Waker')
}
$apk = Join-Path $here 'PC-Waker.apk'
Run "$bt\apksigner.bat" @('sign', '--ks', $ks, '--ks-key-alias', 'pcwaker', '--ks-pass', "file:$passFile",
    '--out', $apk, "$out\aligned.apk")
Run "$bt\apksigner.bat" @('verify', '--print-certs', $apk)
Write-Host "Built $apk ($versionName, code $versionCode, $([int]((Get-Item $apk).Length / 1KB)) KB)"

# What the app's update check reads (PC-Waker.json in the latest GitHub release).
$info = Join-Path $here 'PC-Waker.json'
$json = [ordered]@{ versionCode = $versionCode; versionName = $versionName; size = (Get-Item $apk).Length } | ConvertTo-Json -Compress
[IO.File]::WriteAllText($info, $json)

if ($Release) {
    $repo = 'Filipeno/pc-waker'
    $tag = "v$Release"
    $notes = Join-Path $out 'notes.md'
    [IO.File]::WriteAllText($notes, "Install **PC-Waker.apk** on the phone. Installed copies offer this update on their next start.`n")
    Run 'gh' @('release', 'create', $tag, $apk, $info, '-R', $repo, '--title', "PC Waker $Release", '--notes-file', $notes, '--latest')
    Write-Host "Released $tag on GitHub"
    # Old builds check the Pi instead. APK first, version file last: a phone never sees a version whose APK isn't there yet.
    & scp $apk 'pi:pc-waker/downloads/PC-Waker.apk'
    if ($LASTEXITCODE -eq 0) { & scp $info 'pi:pc-waker/downloads/PC-Waker.json' }
    if ($LASTEXITCODE -ne 0) { Write-Warning 'Copy to the Pi failed (only matters for builds older than 1.1.0)' }
}
