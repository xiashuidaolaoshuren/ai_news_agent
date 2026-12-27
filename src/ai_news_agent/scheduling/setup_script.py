"""Generate an inspectable PowerShell setup script for Windows Task Scheduler.

Pure stdlib only: this module never reads environment variables, ``.env``, or
``CredentialsProvider`` so generated scripts cannot embed secrets.
"""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath

DEFAULT_TASK_NAME = "AI News Agent Scheduled Digest"
SETUP_SCRIPT_FILENAME = "setup-scheduled-digest.ps1"
TASK_PATH = "\\"
TASK_MARKER = "[ai-news-agent:scheduled-digest:v1]"
TASK_DESCRIPTION = (
    "Runs ai-news-agent scheduled-run every 15 minutes for daily digest delivery. "
    f"{TASK_MARKER}"
)

_PYTHON_STEMS = frozenset({"python", "pythonw", "python3"})

_SCRIPT_TEMPLATE = """\
# Setup script for AI News Agent Scheduled Digest (Windows Task Scheduler)
# Inspect this script before running it. It registers a task for the current
# user that runs only while signed in or locked, without elevation or wake timers.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$TaskName = {task_name_lit}
$TaskPath = {task_path_lit}
$TaskMarker = {task_marker_lit}
$Description = {description_lit}
$Executable = {executable_lit}
$Argument = {argument_lit}
$WorkingDirectory = {working_directory_lit}

function Get-SafeProperty {{
    param($Object, [string]$Name)
    if ($null -eq $Object) {{
        return $null
    }}
    $prop = $Object.PSObject.Properties[$Name]
    if ($null -eq $prop) {{
        return $null
    }}
    return $prop.Value
}}

function ConvertTo-NormalizedString {{
    param($Value)
    if ($null -eq $Value) {{
        return ''
    }}
    return [string]$Value
}}

function ConvertTo-NormalizedBool {{
    param($Value)
    if ($null -eq $Value) {{
        return ''
    }}
    if ($Value -is [bool]) {{
        if ($Value) {{ return 'True' }} else {{ return 'False' }}
    }}
    return [string]$Value
}}

function ConvertTo-NormalizedDuration {{
    param($Value)
    if ($null -eq $Value) {{
        return ''
    }}
    if ($Value -is [TimeSpan]) {{
        return $Value.ToString()
    }}
    $text = [string]$Value
    if ([string]::IsNullOrWhiteSpace($text)) {{
        return ''
    }}
    try {{
        return [System.Xml.XmlConvert]::ToTimeSpan($text).ToString()
    }} catch {{
        return $text.Trim()
    }}
}}

function ConvertTo-NormalizedRepetitionDuration {{
    param($Value)
    $text = ConvertTo-NormalizedString $Value
    if ([string]::IsNullOrWhiteSpace($text)) {{
        return 'Indefinite'
    }}
    return (ConvertTo-NormalizedDuration $text)
}}

function ConvertTo-NormalizedStartBoundary {{
    param($Value, [DateTimeOffset]$ReferenceTime)
    if ($null -eq $Value) {{
        return 'Missing'
    }}
    $parsed = [DateTimeOffset]::MinValue
    $raw = ''
    if ($Value -is [DateTimeOffset]) {{
        $parsed = $Value
        $raw = $parsed.ToString('o', [System.Globalization.CultureInfo]::InvariantCulture)
    }} elseif ($Value -is [DateTime]) {{
        $parsed = [DateTimeOffset]$Value
        $raw = $parsed.ToString('o', [System.Globalization.CultureInfo]::InvariantCulture)
    }} else {{
        $raw = [string]$Value
        if ([string]::IsNullOrWhiteSpace($raw)) {{
            return 'Missing'
        }}
        $raw = $raw.Trim()
        $styles = [System.Globalization.DateTimeStyles]::AssumeLocal -bor [System.Globalization.DateTimeStyles]::AllowWhiteSpaces
        if (-not [DateTimeOffset]::TryParse($raw, [System.Globalization.CultureInfo]::InvariantCulture, $styles, [ref]$parsed)) {{
            return "Invalid ($raw)"
        }}
    }}
    if ($parsed -le $ReferenceTime) {{
        return 'Active (<= now)'
    }}
    return "Future ($raw)"
}}

function ConvertTo-NormalizedSid {{
    param([string]$UserId)
    if ([string]::IsNullOrWhiteSpace($UserId)) {{
        return ''
    }}
    $trimmed = $UserId.Trim()
    try {{
        return (New-Object System.Security.Principal.SecurityIdentifier($trimmed)).Value
    }} catch {{
        # Not already a SID; translate NTAccount name below.
    }}
    try {{
        $account = New-Object System.Security.Principal.NTAccount($trimmed)
        return $account.Translate([System.Security.Principal.SecurityIdentifier]).Value
    }} catch {{
        return $trimmed.ToLowerInvariant()
    }}
}}

function Get-CimClassName {{
    param($Object)
    if ($null -eq $Object) {{
        return ''
    }}
    $cimClass = Get-SafeProperty $Object 'CimClass'
    if ($null -ne $cimClass) {{
        $name = Get-SafeProperty $cimClass 'CimClassName'
        if ($null -ne $name) {{
            return [string]$name
        }}
    }}
    return ''
}}

function Get-NormalizedTaskState {{
    param($Task, [DateTimeOffset]$ReferenceTime)
    $principal = Get-SafeProperty $Task 'Principal'
    $settings = Get-SafeProperty $Task 'Settings'

    $rawTriggers = Get-SafeProperty $Task 'Triggers'
    $triggers = @()
    if ($null -ne $rawTriggers) {{
        $triggers = @($rawTriggers)
    }}
    $firstTrigger = $null
    if ($triggers.Count -gt 0) {{
        $firstTrigger = $triggers[0]
    }}
    $repetition = Get-SafeProperty $firstTrigger 'Repetition'

    $rawActions = Get-SafeProperty $Task 'Actions'
    $actions = @()
    if ($null -ne $rawActions) {{
        $actions = @($rawActions)
    }}
    $firstAction = $null
    if ($actions.Count -gt 0) {{
        $firstAction = $actions[0]
    }}

    return [ordered]@{{
        Description                = ConvertTo-NormalizedString (Get-SafeProperty $Task 'Description')
        PrincipalUser              = ConvertTo-NormalizedSid (ConvertTo-NormalizedString (Get-SafeProperty $principal 'UserId'))
        LogonType                  = ConvertTo-NormalizedString (Get-SafeProperty $principal 'LogonType')
        RunLevel                   = ConvertTo-NormalizedString (Get-SafeProperty $principal 'RunLevel')
        TriggerCount               = [string]$triggers.Count
        TriggerType                = Get-CimClassName $firstTrigger
        TriggerEnabled             = ConvertTo-NormalizedBool (Get-SafeProperty $firstTrigger 'Enabled')
        TriggerStartBoundary       = ConvertTo-NormalizedStartBoundary (Get-SafeProperty $firstTrigger 'StartBoundary') $ReferenceTime
        RepetitionInterval         = ConvertTo-NormalizedDuration (Get-SafeProperty $repetition 'Interval')
        RepetitionDuration         = ConvertTo-NormalizedRepetitionDuration (Get-SafeProperty $repetition 'Duration')
        TriggerEndBoundary         = ConvertTo-NormalizedString (Get-SafeProperty $firstTrigger 'EndBoundary')
        TriggerExecutionTimeLimit  = ConvertTo-NormalizedDuration (Get-SafeProperty $firstTrigger 'ExecutionTimeLimit')
        TriggerRandomDelay         = ConvertTo-NormalizedDuration (Get-SafeProperty $firstTrigger 'RandomDelay')
        ActionCount                = [string]$actions.Count
        ActionType                 = Get-CimClassName $firstAction
        Execute                    = ConvertTo-NormalizedString (Get-SafeProperty $firstAction 'Execute')
        Arguments                  = ConvertTo-NormalizedString (Get-SafeProperty $firstAction 'Arguments')
        WorkingDirectory           = ConvertTo-NormalizedString (Get-SafeProperty $firstAction 'WorkingDirectory')
        Enabled                    = ConvertTo-NormalizedBool (Get-SafeProperty $settings 'Enabled')
        StartWhenAvailable         = ConvertTo-NormalizedBool (Get-SafeProperty $settings 'StartWhenAvailable')
        WakeToRun                  = ConvertTo-NormalizedBool (Get-SafeProperty $settings 'WakeToRun')
        ExecutionTimeLimit         = ConvertTo-NormalizedDuration (Get-SafeProperty $settings 'ExecutionTimeLimit')
        AllowHardTerminate         = ConvertTo-NormalizedBool (Get-SafeProperty $settings 'AllowHardTerminate')
        DisallowStartIfOnBatteries = ConvertTo-NormalizedBool (Get-SafeProperty $settings 'DisallowStartIfOnBatteries')
        StopIfGoingOnBatteries     = ConvertTo-NormalizedBool (Get-SafeProperty $settings 'StopIfGoingOnBatteries')
        MultipleInstances          = ConvertTo-NormalizedString (Get-SafeProperty $settings 'MultipleInstances')
        RunOnlyIfIdle              = ConvertTo-NormalizedBool (Get-SafeProperty $settings 'RunOnlyIfIdle')
        RunOnlyIfNetworkAvailable  = ConvertTo-NormalizedBool (Get-SafeProperty $settings 'RunOnlyIfNetworkAvailable')
    }}
}}

$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$Action = New-ScheduledTaskAction -Execute $Executable -Argument $Argument -WorkingDirectory $WorkingDirectory
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 15)
$ReferenceTime = [DateTimeOffset]::Now
$Principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
    -MultipleInstances IgnoreNew

$DesiredTask = [pscustomobject]@{{
    Description = $Description
    Principal   = $Principal
    Triggers    = @($Trigger)
    Actions     = @($Action)
    Settings    = $Settings
}}

$existing = Get-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -ErrorAction SilentlyContinue
if ($null -eq $existing) {{
    Register-ScheduledTask `
        -TaskName $TaskName `
        -TaskPath $TaskPath `
        -Action $Action `
        -Trigger $Trigger `
        -Principal $Principal `
        -Settings $Settings `
        -Description $Description | Out-Null
    Write-Output "Registered scheduled task '$TaskPath$TaskName'."
    exit 0
}}

$existingDescription = ConvertTo-NormalizedString (Get-SafeProperty $existing 'Description')
if ([string]::IsNullOrEmpty($existingDescription) -or -not $existingDescription.Contains($TaskMarker)) {{
    Write-Output "Refusing to modify unrelated scheduled task '$TaskPath$TaskName': description is missing ownership marker $TaskMarker."
    exit 1
}}

$currentState = Get-NormalizedTaskState $existing $ReferenceTime
$desiredState = Get-NormalizedTaskState $DesiredTask $ReferenceTime
$desiredState['TriggerType'] = 'MSFT_TaskTimeTrigger'
$desiredState['ActionType'] = 'MSFT_TaskExecAction'
$diffs = @()
foreach ($key in $desiredState.Keys) {{
    $curVal = $currentState[$key]
    $desVal = $desiredState[$key]
    if ($curVal -cne $desVal) {{
        $diffs += [pscustomobject]@{{
            Field   = $key
            Current = $curVal
            Desired = $desVal
        }}
    }}
}}

if ($diffs.Count -eq 0) {{
    Write-Output "Scheduled task '$TaskPath$TaskName' is already up to date. No changes made."
    exit 0
}}

Write-Output "Scheduled task '$TaskPath$TaskName' differs from the desired configuration:"
foreach ($diff in $diffs) {{
    Write-Output "  $($diff.Field):"
    Write-Output "    current: $($diff.Current)"
    Write-Output "    desired: $($diff.Desired)"
}}

$answer = Read-Host "Update task '$TaskPath$TaskName'? [y/N]"
if ($null -eq $answer -or $answer.Trim() -notmatch '^(?i:y|yes)$') {{
    Write-Output "Cancelled. No changes made."
    exit 0
}}

Register-ScheduledTask `
    -TaskName $TaskName `
    -TaskPath $TaskPath `
    -Action $Action `
    -Trigger $Trigger `
    -Principal $Principal `
    -Settings $Settings `
    -Description $Description `
    -Force | Out-Null
Write-Output "Updated scheduled task '$TaskPath$TaskName'."
exit 0
"""


def _coerce_and_validate_text(value: str | Path, label: str) -> str:
    text = os.fspath(value)
    if not isinstance(text, str):
        raise ValueError(f"{label} must be a string or path")
    if not text or not text.strip():
        raise ValueError(f"{label} must not be empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError(f"{label} must not contain ASCII control characters")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        raise ValueError(f"{label} must not contain lone surrogate code points")
    return text


def _validate_absolute_path(value: str | Path, label: str) -> str:
    text = _coerce_and_validate_text(value, label)
    if not PureWindowsPath(text).is_absolute():
        raise ValueError(f"{label} must be an absolute path: {text!r}")
    return text


def _validate_task_name(value: str) -> str:
    text = _coerce_and_validate_text(value, "task_name")
    if "\\" in text or "/" in text:
        raise ValueError("task_name must not contain path separators")
    return text


def _ps_single_quote(value: str) -> str:
    """Emit a pure-ASCII PowerShell literal preserving the exact Unicode string.

    Printable ASCII strings use a verbatim single-quoted literal (with ``'``
    doubled). Strings containing any non-ASCII code point are chunked into
    maximal printable-ASCII ``'...'`` runs, ``[char]0xHHHH`` casts (BMP), and
    ``[char]::ConvertFromUtf32(0x...)`` calls (non-BMP), joined with
    ``-join @(...)`` so Windows PowerShell 5.1 parses BOM-less files identically
    under every ANSI codepage.
    """
    if all(0x20 <= ord(ch) <= 0x7E for ch in value):
        return f"'{value.replace(chr(39), chr(39) * 2)}'"

    parts: list[str] = []
    ascii_run: list[str] = []

    def _flush_ascii() -> None:
        if ascii_run:
            chunk = "".join(ascii_run).replace("'", "''")
            parts.append(f"'{chunk}'")
            ascii_run.clear()

    for ch in value:
        cp = ord(ch)
        if 0x20 <= cp <= 0x7E:
            ascii_run.append(ch)
        elif 0xD800 <= cp <= 0xDFFF:
            raise ValueError("value must not contain lone surrogate code points")
        elif cp <= 0xFFFF:
            _flush_ascii()
            parts.append(f"[char]0x{cp:04X}")
        else:
            _flush_ascii()
            parts.append(f"[char]::ConvertFromUtf32(0x{cp:X})")

    _flush_ascii()
    return f"-join @({', '.join(parts)})"


def _quote_windows_arg(value: str) -> str:
    """Quote an argument according to Windows CommandLineToArgvW / MSVCRT rules."""
    parts: list[str] = ['"']
    backslashes = 0
    for ch in value:
        if ch == "\\":
            backslashes += 1
        elif ch == '"':
            parts.append("\\" * (backslashes * 2 + 1))
            parts.append('"')
            backslashes = 0
        else:
            if backslashes:
                parts.append("\\" * backslashes)
                backslashes = 0
            parts.append(ch)
    if backslashes:
        parts.append("\\" * (backslashes * 2))
    parts.append('"')
    return "".join(parts)


def _build_arguments(executable: str, db_path: str) -> str:
    quoted_db = _quote_windows_arg(db_path)
    stem = PureWindowsPath(executable).stem.lower()
    command = f"scheduled-run --db-path {quoted_db}"
    if stem in _PYTHON_STEMS:
        return f"-m ai_news_agent.cli {command}"
    return command


def generate_setup_script(
    executable: str | Path,
    working_directory: str | Path,
    db_path: str | Path,
    *,
    task_name: str = DEFAULT_TASK_NAME,
) -> str:
    """Generate an inspectable PowerShell script that registers the 15-minute task."""
    exe = _validate_absolute_path(executable, "executable")
    cwd = _validate_absolute_path(working_directory, "working_directory")
    db = _validate_absolute_path(db_path, "db_path")
    name = _validate_task_name(task_name)
    arguments = _build_arguments(exe, db)

    return _SCRIPT_TEMPLATE.format(
        task_name_lit=_ps_single_quote(name),
        task_path_lit=_ps_single_quote(TASK_PATH),
        task_marker_lit=_ps_single_quote(TASK_MARKER),
        description_lit=_ps_single_quote(TASK_DESCRIPTION),
        executable_lit=_ps_single_quote(exe),
        argument_lit=_ps_single_quote(arguments),
        working_directory_lit=_ps_single_quote(cwd),
    )
