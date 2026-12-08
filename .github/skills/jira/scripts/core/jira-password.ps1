<#
.SYNOPSIS
    Ask for the Jira personal access token in a native Windows dialog and store it.

.DESCRIPTION
    Counterpart to core/cb-password.ps1 of the codebeamer skill, for ~/.env.jira.

    Shows a small WinForms window with a masked input box and writes the value
    straight into the credential file, preserving every other key already in it.

    The token NEVER travels through stdout, a command line, an environment
    variable or an agent-owned terminal - a GUI window owns the keyboard focus,
    so keystrokes cannot be intercepted by whoever started this script.

    Note: Jira Server/Data Center authenticates with a personal access token,
    not with the account password. Changing the Windows/AD password can
    invalidate an existing token, which is why this dialog exists.

    Exit codes:  0 = saved, 1 = cancelled by the user, 2 = error.

.PARAMETER EnvFile
    Credential file to update. Defaults to "$HOME\.env.jira".

.PARAMETER Url
    Shown read-only in the dialog so the user sees which server is meant.

.PARAMETER Username
    Shown read-only in the dialog. Written to JIRA_USER_ID when given.

.PARAMETER Reason
    Optional extra line, e.g. "HTTP 401 - the stored token was rejected".
#>
[CmdletBinding()]
param(
    [string]$EnvFile = (Join-Path $HOME '.env.jira'),
    [string]$Url = '',
    [string]$Username = '',
    [string]$Reason = ''
)

$ErrorActionPreference = 'Stop'

# -- Value quoting ------------------------------------------------------------
# A token may begin or end with a quote character, so the value is written as an
# escaped, double-quoted string and read back the same way.  Stripping quotes
# blindly would mangle such a token and produce an endless 401.
function ConvertFrom-EnvValue([string]$raw) {
    $value = $raw.Trim()
    if ($value.Length -ge 2 -and $value[0] -eq '"' -and $value[-1] -eq '"') {
        $body = $value.Substring(1, $value.Length - 2)
        $out = New-Object System.Text.StringBuilder
        $escaped = $false
        foreach ($char in $body.ToCharArray()) {
            if ($escaped) { [void]$out.Append($char); $escaped = $false }
            elseif ($char -eq '\') { $escaped = $true }
            else { [void]$out.Append($char) }
        }
        if ($escaped) { [void]$out.Append('\') }
        return $out.ToString()
    }
    if ($value.Length -ge 2 -and $value[0] -eq "'" -and $value[-1] -eq "'") {
        return $value.Substring(1, $value.Length - 2)
    }
    return $value
}

function ConvertTo-EnvValue([string]$value) {
    '"' + $value.Replace('\', '\\').Replace('"', '\"') + '"'
}

try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
}
catch {
    Write-Error "Windows Forms is not available: $($_.Exception.Message)"
    exit 2
}

[System.Windows.Forms.Application]::EnableVisualStyles()

# -- Existing values ----------------------------------------------------------
$existing = [ordered]@{}
if (Test-Path -LiteralPath $EnvFile) {
    foreach ($line in Get-Content -LiteralPath $EnvFile) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith('#') -or ($trimmed -notmatch '=')) { continue }
        $key, $value = $trimmed -split '=', 2
        $existing[$key.Trim()] = ConvertFrom-EnvValue $value
    }
}
if (-not $Url) { $Url = [string]$existing['JIRA_URL'] }
if (-not $Username) { $Username = [string]$existing['JIRA_USER_ID'] }

# -- Dialog -------------------------------------------------------------------
$form = New-Object System.Windows.Forms.Form
$form.Text = 'Jira personal access token'
$form.ClientSize = New-Object System.Drawing.Size(520, 260)
$form.FormBorderStyle = 'FixedDialog'
$form.StartPosition = 'CenterScreen'
$form.MaximizeBox = $false
$form.MinimizeBox = $false
$form.TopMost = $true

function New-Label([string]$text, [int]$top, [bool]$bold = $false) {
    $label = New-Object System.Windows.Forms.Label
    $label.Text = $text
    $label.AutoSize = $false
    $label.Location = New-Object System.Drawing.Point(16, $top)
    $label.Size = New-Object System.Drawing.Size(488, 18)
    if ($bold) {
        $label.Font = New-Object System.Drawing.Font($label.Font, [System.Drawing.FontStyle]::Bold)
    }
    return $label
}

$top = 14
if ($Reason) {
    $reasonLabel = New-Label $Reason $top $true
    $reasonLabel.ForeColor = [System.Drawing.Color]::FromArgb(176, 0, 32)
    $form.Controls.Add($reasonLabel)
    $top += 26
}

$form.Controls.Add((New-Label "Server:   $Url" $top))
$top += 22
$form.Controls.Add((New-Label "User:     $Username" $top))
$top += 28

$hintLabel = New-Label 'Create a new token: Jira profile menu -> Personal Access Tokens' $top
$hintLabel.ForeColor = [System.Drawing.Color]::FromArgb(90, 90, 90)
$form.Controls.Add($hintLabel)
$top += 24

$linkLabel = New-Object System.Windows.Forms.LinkLabel
$linkLabel.Text = "$Url/secure/ViewProfile.jspa"
$linkLabel.AutoSize = $false
$linkLabel.Location = New-Object System.Drawing.Point(16, $top)
$linkLabel.Size = New-Object System.Drawing.Size(488, 18)
$linkLabel.Add_LinkClicked({
        if ($Url) { Start-Process "$Url/secure/ViewProfile.jspa" }
    })
$form.Controls.Add($linkLabel)
$top += 30

$form.Controls.Add((New-Label 'Personal access token:' $top))
$top += 20

$tokenBox = New-Object System.Windows.Forms.TextBox
$tokenBox.UseSystemPasswordChar = $true
$tokenBox.Location = New-Object System.Drawing.Point(16, $top)
$tokenBox.Size = New-Object System.Drawing.Size(488, 24)
$form.Controls.Add($tokenBox)
$top += 34

$showBox = New-Object System.Windows.Forms.CheckBox
$showBox.Text = 'Show token'
$showBox.Location = New-Object System.Drawing.Point(16, $top)
$showBox.Size = New-Object System.Drawing.Size(200, 22)
$showBox.Add_CheckedChanged({ $tokenBox.UseSystemPasswordChar = -not $showBox.Checked })
$form.Controls.Add($showBox)

$okButton = New-Object System.Windows.Forms.Button
$okButton.Text = 'Save'
$okButton.DialogResult = [System.Windows.Forms.DialogResult]::OK
$okButton.Location = New-Object System.Drawing.Point(328, ($form.ClientSize.Height - 42))
$okButton.Size = New-Object System.Drawing.Size(84, 28)
$form.Controls.Add($okButton)

$cancelButton = New-Object System.Windows.Forms.Button
$cancelButton.Text = 'Cancel'
$cancelButton.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
$cancelButton.Location = New-Object System.Drawing.Point(420, ($form.ClientSize.Height - 42))
$cancelButton.Size = New-Object System.Drawing.Size(84, 28)
$form.Controls.Add($cancelButton)

$form.AcceptButton = $okButton
$form.CancelButton = $cancelButton
$form.Add_Shown({ $form.Activate(); $tokenBox.Focus() })

$result = $form.ShowDialog()
$token = $tokenBox.Text
$form.Dispose()

if ($result -ne [System.Windows.Forms.DialogResult]::OK) {
    Write-Output 'CANCELLED'
    exit 1
}
if (-not $token) {
    Write-Output 'CANCELLED'
    exit 1
}

# -- Write the credential file ------------------------------------------------
# DPAPI ties the ciphertext to this Windows account on this machine, so a copied
# credential file is worthless to anyone else.  lib/config.py decrypts the
# JIRA_PERSONAL_TOKEN_DPAPI entry transparently.
$protected = $null
try {
    $secure = ConvertTo-SecureString -String $token -AsPlainText -Force
    $protected = ConvertFrom-SecureString -SecureString $secure
    $secure.Dispose()
}
catch {
    $protected = $null
}

if ($protected) {
    $existing['JIRA_PERSONAL_TOKEN_DPAPI'] = $protected
    $existing.Remove('JIRA_PERSONAL_TOKEN')
}
else {
    $existing['JIRA_PERSONAL_TOKEN'] = $token
    $existing.Remove('JIRA_PERSONAL_TOKEN_DPAPI')
}
if ($Url) { $existing['JIRA_URL'] = $Url }
if ($Username) { $existing['JIRA_USER_ID'] = $Username }

$lines = @(
    '# Jira credentials - managed by the jira skill',
    '# DO NOT commit this file to version control.'
)
foreach ($key in $existing.Keys) { $lines += "$key=$(ConvertTo-EnvValue ([string]$existing[$key]))" }

# ASCII, no BOM: the config loader reads the file line by line as UTF-8 and a
# BOM would end up inside the first key name.
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllLines($EnvFile, $lines, $utf8NoBom)

# Only the owner may read it.  Inherited profile permissions can include
# administrators and backup agents, which is more than a credential needs.
try {
    $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl = Get-Acl -LiteralPath $EnvFile
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($rule in @($acl.Access)) { [void]$acl.RemoveAccessRule($rule) }
    $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(
                $me, 'FullControl', 'None', 'None', 'Allow')))
    Set-Acl -LiteralPath $EnvFile -AclObject $acl
}
catch {
    Write-Warning "Could not restrict the permissions of ${EnvFile}: $($_.Exception.Message)"
}

Remove-Variable token, protected -ErrorAction SilentlyContinue
Write-Output 'SAVED'
exit 0
