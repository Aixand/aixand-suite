param(
    [Parameter(Mandatory=$true)][ValidateSet('desktop','client','server')][string]$Role,
    [Parameter(Mandatory=$true)][string]$Artifact,
    [Parameter(Mandatory=$true)][string]$Evidence
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$source = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$sourceRevision = $env:SUITE_CANDIDATE_SOURCE
$version = $env:SUITE_CANDIDATE_VERSION
$sequence = [long]$env:SUITE_CANDIDATE_SEQUENCE
$target = 'windows-x86_64-msvc'
$osBuild = [int](Get-CimInstance Win32_OperatingSystem).BuildNumber
if ($env:PROCESSOR_ARCHITECTURE -ne 'AMD64' -or $env:GITHUB_ACTIONS -ne 'true') {
    throw 'Use a disposable GitHub Actions Windows x64 runner.'
}
$receipts = @(Get-ChildItem -LiteralPath $Artifact -Filter 'installers.json' -Recurse -File)
if ($receipts.Count -ne 1) { throw 'Expected a single installer build receipt.' }
$receiptFile = $receipts[0].FullName
$receipt = Get-Content -LiteralPath $receiptFile -Raw | ConvertFrom-Json

function Invoke-QualificationProcess([string]$Program, [string[]]$Arguments, [string]$Directory, [string]$Log, [int]$Timeout) {
    $startInfo = [Diagnostics.ProcessStartInfo]::new($Program)
    $startInfo.WorkingDirectory = $Directory
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    foreach ($argument in $Arguments) { $startInfo.ArgumentList.Add($argument) }
    $process = [Diagnostics.Process]::Start($startInfo)
    try {
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        if (!$process.WaitForExit($Timeout * 1000)) {
            $process.Kill($true)
            $process.WaitForExit()
            throw "Qualification process timed out after $Timeout seconds."
        }
        [IO.File]::WriteAllText($Log + '.stdout.log', $stdout.GetAwaiter().GetResult())
        [IO.File]::WriteAllText($Log + '.stderr.log', $stderr.GetAwaiter().GetResult())
        return $process.ExitCode
    } finally {
        $process.Dispose()
    }
}
$evidenceRoot = (New-Item -ItemType Directory -Path $Evidence -Force).FullName
$report = Join-Path $evidenceRoot 'result.json'
$results = [ordered]@{}
$initialEnvironment = @{}
foreach ($key in @('HOME','USERPROFILE','APPDATA','LOCALAPPDATA','TMP','TEMP','AIXAND_LOCAL_HOME','AIXAND_SHARED_PRODUCT_PREFIX','AIXAND_SKIP_PATH_REGISTRATION')) {
    $initialEnvironment[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
}
function Reset-FixtureEnvironment {
    foreach ($key in $initialEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($key, $initialEnvironment[$key], 'Process')
    }
}
function Invoke-Check([string]$Step, [string]$Program, [string[]]$Arguments, [int]$TimeoutSeconds = 1200) {
    Write-Output "$caseRole $Step"
    $start = Get-Date
    $exitCode = Invoke-QualificationProcess $Program $Arguments $caseRoot (Join-Path $caseRoot $Step) $TimeoutSeconds
    $checks.Add([ordered]@{ name = $Step; exitCode = $exitCode; seconds = [math]::Round(((Get-Date)-$start).TotalSeconds, 2) })
    if ($exitCode -ne 0) { throw "$Step failed with exit code $exitCode." }
}
function Check-Manifest([string]$Runtime) {
    $manifest = Get-Content -LiteralPath (Join-Path $Runtime 'manifest.json') -Raw | ConvertFrom-Json
    $trust = Get-Content -LiteralPath (Join-Path $Runtime 'update-config.json') -Raw | ConvertFrom-Json
    if ($manifest.version -ne $version -or $manifest.releaseSequence -ne $sequence -or $manifest.build -ne $candidate.build -or $manifest.installation.role -ne $caseRole -or !$trust.enabled) {
        throw 'Installed runtime does not match the candidate receipt and update configuration.'
    }
    $kit = Get-Content -LiteralPath (Join-Path $Runtime 'products\catalog.json') -Raw | ConvertFrom-Json
    $expected = @{
        undercurrent='0.1.0-beta.1'; carrier='0.1.0-beta.1'; runner='0.1.0-alpha.3';
        'orchestration-mcp'='0.1.0-alpha.3'; 'agent-manager'='0.1.3-beta.2';
        'conversation-manager'='0.1.3-beta.1'; 'mcp-manager'='0.1.0-beta.1';
        'prompt-manager'='0.1.0-beta.1'; 'skill-manager'='0.1.0-beta.1'
    }
    $actual = @{}
    foreach ($assembly in $kit.assemblies) {
        $versions = @($assembly.products.PSObject.Properties.Value | ForEach-Object version)
        if ($versions.Count -ne 1) { throw 'Unexpected bundled product.' }
        $actual[$assembly.id] = $versions[0]
    }
    if ($actual.Count -ne $expected.Count) { throw 'Incomplete beta product kit.' }
    foreach ($key in $expected.Keys) {
        if ($actual[$key] -cne $expected[$key]) { throw "Unexpected bundled version of $key." }
    }
}
function Assert-ConnectDownloads {
    $log = Join-Path $caseRoot 'runtime.stdout.log'
    if (!(Select-String -LiteralPath $log -Pattern 'Verified three authenticated Connect downloads' -Quiet -SimpleMatch)) {
        throw 'Managed Connect download proof is missing.'
    }
    $checks.Add(@{ name = 'managed-connect-downloads'; exitCode = 0 })
}
function Test-Window([string]$Executable) {
    $process = Start-Process -FilePath $Executable -WorkingDirectory (Split-Path $Executable) -PassThru
    try {
        for ($attempt = 0; $attempt -lt 90; $attempt++) {
            $process.Refresh()
            if ($process.HasExited -or $process.MainWindowHandle -ne 0) { break }
            Start-Sleep -Milliseconds 500
        }
        if ($process.HasExited -or $process.SessionId -eq 0 -or $process.MainWindowHandle -eq 0) {
            throw 'The installer did not produce a running interactive Windows application.'
        }
        $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object OwningProcess -eq $process.Id)
        if ($listeners.Count) { throw 'The application window opened an unexpected TCP listener.' }
        $checks.Add(@{ name = 'native-window-without-backend-listener'; exitCode = 0; interactiveSession = $true })
    } finally {
        if (!$process.HasExited) { & taskkill.exe /PID $process.Id /T /F | Out-Null }
        $process.WaitForExit(15000) | Out-Null
    }
}

function Assert-UnchangedMarker {
    if (!(Test-Path -LiteralPath $marker) -or (Get-Content -LiteralPath $marker -Raw).Trim() -ne 'retain test data') {
        throw 'The installer did not preserve the qualification workspace.'
    }
}
try {
    foreach ($caseRole in @($Role)) {
        Reset-FixtureEnvironment
        $caseRoot = Join-Path $evidenceRoot $caseRole
        New-Item -ItemType Directory -Path $caseRoot -Force | Out-Null
        $candidate = $receipt.editions | Where-Object role -eq $caseRole
        if (!$candidate) { throw 'Installer receipt is missing the selected role.' }
        $files = @($candidate.installers | Where-Object { $_ -match '-setup\.exe$' })
        if ($files.Count -ne 1 -or [IO.Path]::GetFileName($files[0]) -cne $files[0]) {
            throw "Expected one installer for $caseRole."
        }
        $name = $files[0]
        $package = Join-Path (Join-Path (Split-Path $receiptFile) $caseRole) $name
        $sha = (Get-FileHash -LiteralPath $package -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($candidate.installer_sha256.$name -ne $sha) { throw 'Installer package checksum mismatch.' }
        $checks = New-Object 'System.Collections.Generic.List[object]'
        $pass = $false
        $problem = $null
        $fixtureHome = Join-Path $caseRoot 'home'
        $workspace = Join-Path $caseRoot 'state'
        $targetDirectory = Join-Path $caseRoot 'app'
        $env:HOME = $fixtureHome
        $env:USERPROFILE = $fixtureHome
        $env:APPDATA = Join-Path $fixtureHome 'roaming'
        $env:LOCALAPPDATA = Join-Path $fixtureHome 'local'
        $env:TEMP = Join-Path $caseRoot 'tmp'
        $env:TMP = $env:TEMP
        $env:AIXAND_LOCAL_HOME = $workspace
        $env:AIXAND_SHARED_PRODUCT_PREFIX = Join-Path $caseRoot 'products'
        $env:AIXAND_SKIP_PATH_REGISTRATION = '1'
        New-Item -ItemType Directory -Path $fixtureHome,$workspace,$env:APPDATA,$env:LOCALAPPDATA,$env:TEMP -Force | Out-Null
        $marker = Join-Path $workspace 'retained-fixture'
        Set-Content -LiteralPath $marker -Value 'retain test data'
        try {
            if ($caseRole -eq 'server') {
                $startup = Join-Path $targetDirectory 'server-installation.json'
                Invoke-Check 'installer-version' $package @('--version')
                if ((Get-Content -LiteralPath (Join-Path $caseRoot 'installer-version.stdout.log') -Raw).Trim() -ne $version) {
                    throw 'Server setup reported a different version.'
                }
                Invoke-Check 'install' $package @('install','--directory',$targetDirectory,'--configure-later','--installation-mode','isolated','--yes')
                $installation = Get-Content -LiteralPath $startup -Raw | ConvertFrom-Json
                if ($installation.workspace -ne $workspace) { throw 'Wrong Server workspace.' }
                $runtime = Join-Path $targetDirectory 'runtime'
                Check-Manifest $runtime
                $node = Join-Path $runtime 'node\node.exe'
                Invoke-Check 'runtime' $node @((Join-Path $source 'scripts\runtime\verify-server.mjs'),$runtime)
                Assert-ConnectDownloads
                Invoke-Check 'repair' $package @('repair','--directory',$targetDirectory,'--configure-later','--yes')
                Assert-UnchangedMarker
                Invoke-Check 'uninstall' $package @('uninstall','--directory',$targetDirectory,'--remove-target','application','--yes')
                if (Test-Path -LiteralPath $startup) { throw 'The Server installation receipt still exists.' }
            } else {
                $appName = if ($caseRole -eq 'desktop') { 'Aixand' } else { 'Aixand Client' }
                $registry = @("HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$appName", "HKCU:\Software\aixand\$appName")
                $originalLocation = Join-Path $initialEnvironment['LOCALAPPDATA'] $appName
                $existingInstall = $false
                if (Test-Path -LiteralPath $originalLocation) {
                    $existing = Get-Item -LiteralPath $originalLocation -Force
                    $existingInstall = !$existing.PSIsContainer -or ($existing.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                        @(Get-ChildItem -LiteralPath $originalLocation -Force | Where-Object { $_.Name -ne 'local' -or !$_.PSIsContainer }).Count
                }
                if ($existingInstall -or @($registry | Where-Object { Test-Path -LiteralPath $_ }).Count) {
                    throw "Existing $appName installation detected. Keep it outside this fixture."
                }
                Invoke-Check 'install' $package @('/S','/NS',('/D=' + $targetDirectory))
                $exe = Join-Path $targetDirectory ('aixand-' + $caseRole + '.exe')
                if (!(Test-Path -LiteralPath $exe)) { throw 'Application executable missing.' }
                $runtime = Join-Path $targetDirectory 'runtime'
                if ($caseRole -eq 'desktop') {
                    Check-Manifest $runtime
                    $node = Join-Path $runtime 'node\node.exe'
                    $verifier = Join-Path $source 'scripts\runtime\verify-products.mjs'
                    Invoke-Check 'runtime' $node @($verifier,$runtime,'--installed-package') 2400
                    Assert-ConnectDownloads
                } elseif ((Test-Path -LiteralPath $runtime) -or !$candidate.nativeUpdater.trust.enabled -or $candidate.releaseSequence -ne $sequence -or $candidate.version -ne $version) {
                    throw 'Client-only layout or baked update identity did not match.'
                }
                Test-Window $exe
                Invoke-Check 'repair' $package @('/S','/NS',('/D=' + $targetDirectory))
                Assert-UnchangedMarker
                Invoke-Check 'uninstall' (Join-Path $targetDirectory 'uninstall.exe') @('/S',('_?=' + $targetDirectory))
                if (Test-Path -LiteralPath $exe) { throw 'The application executable was not removed.' }
                $locationKey = $registry[1]
                if (Test-Path -LiteralPath $locationKey) {
                    $key = Get-Item -LiteralPath $locationKey
                    if ($key.GetValue('') -ne $targetDirectory -or $key.SubKeyCount -ne 0 -or @($key.GetValueNames()).Count -ne 1) {
                        throw 'The saved installer location is outside the disposable fixture.'
                    }
                    Remove-Item -LiteralPath $locationKey
                }
            }
            Assert-UnchangedMarker
            $checks.Add(@{ name = 'uninstall-preserves-data'; exitCode = 0 })
            $pass = $true
        } catch {
            $problem = $_.Exception.Message
            Write-Output $problem
        } finally {
            $results[$caseRole] = [ordered]@{ passed = $pass; role = $caseRole; target = $target; version = $version;
                sequence = $sequence; sourceRevision = $sourceRevision; osBuild = $osBuild; build = $candidate.build;
                package = $name; packageSha256 = $sha; checks = @($checks.ToArray()); error = $problem }
            $results | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $report
        }
    }
} finally {
    Reset-FixtureEnvironment
}
Write-Output "Qualification report: $report"
if (@($results.Values | Where-Object { !$_.passed }).Count) { exit 1 }
