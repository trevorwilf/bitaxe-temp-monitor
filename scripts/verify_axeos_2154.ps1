# Offline verification for the official v2.15.4 application image.
# This script never contacts a miner and cannot install firmware.
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [string]$Path
)

$ErrorActionPreference = 'Stop'
$source = Get-Item -LiteralPath $Path -ErrorAction Stop
if ($source.PSIsContainer -or $source.PSProvider.Name -ne 'FileSystem') {
    throw 'Select the firmware file.'
}
$digest = (Get-FileHash -LiteralPath $source.FullName -Algorithm SHA256).Hash
if ($digest -eq 'D6307CE762D3FAD529B705AD9C3B8FAE96B66BD35125585B006F132C9DE10184') {
    throw 'Gamma 601 factory image detected. Do not upload this through AxeOS. Use the official v2.15.4 esp-miner.bin application image.'
}
if ($source.Length -gt 4194304) {
    throw 'This file exceeds the 4 MiB OTA slot. Check the release asset before continuing.'
}
if ($source.Length -ne 2700800 -or $digest -ne 'B28CD642025217A333F569FD66D433E65D5CAA02C5BE1A31FDE960F7F32631BD') {
    throw 'File does not match the published v2.15.4 application image.'
}
if ($source.Name -cne 'esp-miner.bin') {
    throw 'The v2.15.4 application content is correct. The AxeOS web form expects the filename esp-miner.bin.'
}
Write-Output 'Verified the official AxeOS v2.15.4 OTA image (2,700,800 bytes). No upload performed.'
