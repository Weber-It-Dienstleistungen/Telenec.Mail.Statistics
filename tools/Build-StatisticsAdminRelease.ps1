[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]{1,127}$')]
    [string]$ExistingPackId,

    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$')]
    [string]$ExistingChannel,

    [Parameter(Mandatory = $true)]
    [ValidatePattern('^\d+\.\d+\.\d+$')]
    [string]$Version
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Paketidentitaet und Kanal muessen fuer bestehende Installationen gleich bleiben.
# "test" ist der aktive Kanal, kein isolierter Testfeed.
# Dieses Skript erstellt ausschliesslich lokale, signierte Releasekandidaten.
if ($ExistingPackId -cne 'Telenec.Mail.Statistics.Admin' -or $ExistingChannel -cne 'test') {
    throw 'Paketidentitaet oder Kanal weicht vom bestehenden Admin-Client ab.'
}
if ([version]$Version -le [version]'0.1.2') {
    throw 'Bereits verteilte Versionen duerfen nicht neu paketiert werden.'
}
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Project = Join-Path $RepoRoot 'Telenec.Mail.Statistics.Admin\Telenec.Mail.Statistics.Admin.csproj'
$CandidateDir = Join-Path $RepoRoot "artifacts\statistics-admin-release-candidates\$ExistingChannel\$Version"
$PublishDir = Join-Path $CandidateDir 'publish'
$ReleaseDir = Join-Path $CandidateDir 'releases'
$VerifyDir = Join-Path $CandidateDir 'verify'
$Metadata = Join-Path $PSScriptRoot 'azure-signing.json'
$MainExe = 'Telenec.Mail.Statistics.Admin.exe'
$FeedName = "releases.$ExistingChannel.json"

if (-not (Get-Command dotnet -ErrorAction SilentlyContinue)) {
    throw 'dotnet wurde nicht gefunden.'
}
if (-not (Get-Command vpk -ErrorAction SilentlyContinue)) {
    throw 'Velopack CLI vpk wurde nicht gefunden.'
}
if (Test-Path -LiteralPath $CandidateDir) {
    throw "Kandidatenverzeichnis existiert bereits, kein Ueberschreiben: $CandidateDir"
}
if (-not (Test-Path -LiteralPath $Metadata -PathType Leaf)) {
    throw 'Azure-Signaturkonfiguration fehlt.'
}

$SdkBin = Join-Path ([Environment]::GetEnvironmentVariable('ProgramFiles(x86)')) 'Windows Kits\10\bin'
$SignTool = Get-ChildItem -LiteralPath $SdkBin -Directory |
    Where-Object { $_.Name -match '^\d+\.\d+\.\d+\.\d+$' } |
    Sort-Object { [version]$_.Name } -Descending |
    ForEach-Object { Join-Path $_.FullName 'x64\signtool.exe' } |
    Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } |
    Select-Object -First 1
if (-not $SignTool) {
    throw 'x64 SignTool wurde nicht gefunden.'
}

function Confirm-SignedFile([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "Zu pruefende Datei fehlt: $Path"
    }
    & $SignTool verify /pa /v /tw $Path
    if ($LASTEXITCODE -ne 0) {
        throw "Signaturpruefung fehlgeschlagen: $Path"
    }

    $Signature = Get-AuthenticodeSignature -LiteralPath $Path
    if ($Signature.Status -ne 'Valid' -or -not $Signature.TimeStamperCertificate) {
        throw "Ungueltige Signatur oder fehlender Zeitstempel: $Path"
    }
    $Publisher = $Signature.SignerCertificate.GetNameInfo(
        [System.Security.Cryptography.X509Certificates.X509NameType]::SimpleName,
        $false
    )
    if ($Publisher -cne 'Telenec Telekommunikation Neustadt GmbH') {
        throw "Unerwarteter Herausgeber: $Publisher"
    }
    Write-Host "Signatur OK: $Path ($Publisher)"
}

[xml]$ProjectXml = Get-Content -LiteralPath $Project -Raw
$ProjectVersion = [string]$ProjectXml.Project.PropertyGroup.Version
if ($ProjectVersion -ne $Version) {
    throw "Clientprojekt hat Version $ProjectVersion, erwartet $Version."
}

Write-Host ''
Write-Host 'Telenec Mail Statistics - Admin-Client-Release'
Write-Host "Version: $Version"
Write-Host "Bestehende Velopack-Paketkennung: $ExistingPackId"
Write-Host "Bisheriger Velopack-Kanal: $ExistingChannel"
Write-Host ''
Write-Host 'Erstelle Windows x64 Release-Publish ...'

& dotnet publish $Project -c Release -r win-x64 --self-contained false -o $PublishDir
if ($LASTEXITCODE -ne 0) {
    throw 'dotnet publish fehlgeschlagen.'
}

if (-not (Test-Path -LiteralPath (Join-Path $PublishDir $MainExe) -PathType Leaf)) {
    throw "Hauptprogramm fehlt: $MainExe"
}

New-Item -ItemType Directory -Path $ReleaseDir -Force | Out-Null

Write-Host 'Erstelle und signiere Velopack-Paket und Setup ...'
& vpk pack --packId $ExistingPackId --packVersion $Version --packDir $PublishDir --mainExe $MainExe --runtime win-x64 --channel $ExistingChannel --outputDir $ReleaseDir --noPortable --azureTrustedSignFile $Metadata
if ($LASTEXITCODE -ne 0) {
    throw 'Velopack-Paketierung oder Azure-Signierung fehlgeschlagen.'
}

$FeedFile = Join-Path $ReleaseDir $FeedName
if (-not (Test-Path -LiteralPath $FeedFile -PathType Leaf)) {
    throw "Velopack Feed fehlt: $FeedName"
}

$Feed = Get-Content -LiteralPath $FeedFile -Raw | ConvertFrom-Json
if (-not $Feed.Assets -or @($Feed.Assets).Count -eq 0) {
    throw "Velopack Feed hat keine Releases."
}

$FullPackages = @(Get-ChildItem -LiteralPath $ReleaseDir -Filter '*-full.nupkg' -File)
$Setups = @(Get-ChildItem -LiteralPath $ReleaseDir -Filter '*-Setup.exe' -File)
if ($FullPackages.Count -ne 1 -or $Setups.Count -ne 1) {
    throw 'Setup oder Full-Updatepaket fehlt. Release nicht veroeffentlichen.'
}

$Ids = @($Feed.Assets | ForEach-Object { $_.PackageId } | Select-Object -Unique)
if ($Ids.Count -ne 1 -or [string]$Ids[0] -ne $ExistingPackId) {
    throw 'PackageId im Release-Feed stimmt nicht mit dem bestehenden Client ueberein.'
}

$Assets = @($Feed.Assets)
if ($Assets.Count -ne 1 -or [string]$Assets[0].Version -ne $Version -or
    [string]$Assets[0].FileName -cne $FullPackages[0].Name) {
    throw 'Feed verweist nicht ausschliesslich auf das erwartete Full-Updatepaket.'
}

Confirm-SignedFile $Setups[0].FullName

Add-Type -AssemblyName System.IO.Compression.FileSystem
[IO.Compression.ZipFile]::ExtractToDirectory($FullPackages[0].FullName, $VerifyDir)
Confirm-SignedFile (Join-Path $VerifyDir "lib\app\$MainExe")
Confirm-SignedFile (Join-Path $VerifyDir 'lib\app\Telenec.Mail.Statistics.Admin.dll')

Write-Host ''
Write-Host '====================================='
Write-Host 'ADMIN-RELEASE SIGNIERT UND VERIFIZIERT'
Write-Host '====================================='
Write-Host "Version: $Version"
Write-Host "PackId: $ExistingPackId"
Write-Host "Channel: $ExistingChannel"
Write-Host "Ordner: $ReleaseDir"
Write-Host ''
Get-ChildItem -LiteralPath $ReleaseDir -File |
    Select-Object Name, Length |
    Format-Table -AutoSize
Write-Host ''
Write-Host 'WICHTIG: Noch nichts veroeffentlicht!'
Write-Host 'Erst isolierten Installations- und Updatetest durchfuehren; Feed nicht ungeprueft aendern.'
