"""Tests for Windows Task Scheduler setup script generation (T11)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from ai_news_agent.cli import build_arg_parser
from ai_news_agent.scheduling import generate_setup_script as exported_generate_setup_script
from ai_news_agent.scheduling.setup_script import (
    DEFAULT_TASK_NAME,
    TASK_MARKER,
    TASK_PATH,
    generate_setup_script,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
README_PATH = REPO_ROOT / "README.md"

DEFAULT_EXE = r"C:\Apps\AI News Agent\.venv\Scripts\ai-news-agent.exe"
DEFAULT_CWD = r"C:\Apps\AI News Agent"
DEFAULT_DB = r"C:\Apps\AI News Agent\data\digest.sqlite"
STUB_TASK_NAME = "AI News Agent Stub Test"


def _run_ps(script: str, *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    assert sys.platform == "win32", "PowerShell checks must run on Windows"
    return subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _ps_quote(value: str) -> str:
    escaped = value
    for ch in ("'", "\u2018", "\u2019", "\u201a", "\u201b"):
        escaped = escaped.replace(ch, ch + ch)
    return f"'{escaped}'"


def _parse_ps_and_extract_vars(script: str, names: tuple[str, ...]) -> dict[str, str]:
    """Parse script with real PS 5.1 parser and extract whitelisted string assignments.

    Each target variable's RHS must be either:
      - a SingleQuoted StringConstantExpressionAst, or
      - a unary ``-join @(...)`` whose elements are strictly SingleQuoted
        strings, ``[char]0xHHHH`` casts, or ``[char]::ConvertFromUtf32(0x...)``
        calls (zero variables, subexpressions, or arbitrary commands).
    """
    names_array = ", ".join(_ps_quote(n) for n in names)
    driver = f"""
$ErrorActionPreference = 'Stop'
$code = [System.IO.File]::ReadAllText($env:AI_NEWS_AGENT_TEST_SCRIPT_PATH, [System.Text.Encoding]::UTF8)
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseInput($code, [ref]$tokens, [ref]$errors)
if ($errors -and $errors.Count -gt 0) {{
    foreach ($err in $errors) {{
        [Console]::Error.WriteLine("$($err.Extent.StartLineNumber):$($err.Extent.StartColumnNumber) $($err.Message)")
    }}
    exit 2
}}

function Read-SafeStringExpr {{
    param($Expr, [string]$VarName)
    if ($Expr -is [System.Management.Automation.Language.StringConstantExpressionAst] -and $Expr.StringConstantType -eq 'SingleQuoted') {{
        return $Expr.Value
    }}
    if ($Expr -is [System.Management.Automation.Language.UnaryExpressionAst] -and $Expr.TokenKind -eq 'Join') {{
        $child = $Expr.Child
        if ($child -isnot [System.Management.Automation.Language.ArrayExpressionAst]) {{
            [Console]::Error.WriteLine("Variable `$$VarName -join operand is not an array expression @(...)")
            exit 3
        }}
        $stmts = $child.SubExpression.Statements
        if ($stmts.Count -ne 1 -or $stmts[0] -isnot [System.Management.Automation.Language.PipelineAst]) {{
            [Console]::Error.WriteLine("Variable `$$VarName -join @(...) must contain exactly one expression statement")
            exit 3
        }}
        $pipe = $stmts[0]
        if ($pipe.PipelineElements.Count -ne 1 -or $pipe.PipelineElements[0] -isnot [System.Management.Automation.Language.CommandExpressionAst]) {{
            [Console]::Error.WriteLine("Variable `$$VarName -join @(...) contains non-expression pipeline element")
            exit 3
        }}
        $inner = $pipe.PipelineElements[0].Expression
        if ($inner -is [System.Management.Automation.Language.ArrayLiteralAst]) {{
            $elements = $inner.Elements
        }} else {{
            $elements = @($inner)
        }}
        $sb = New-Object System.Text.StringBuilder
        foreach ($el in $elements) {{
            if ($el -is [System.Management.Automation.Language.StringConstantExpressionAst] -and $el.StringConstantType -eq 'SingleQuoted') {{
                [void]$sb.Append($el.Value)
            }} elseif ($el -is [System.Management.Automation.Language.ConvertExpressionAst] -and $el.Type.TypeName.FullName -ieq 'char') {{
                $arg = $el.Child
                if ($arg -isnot [System.Management.Automation.Language.ConstantExpressionAst] -or $arg.Extent.Text -notmatch '^0[xX][0-9A-Fa-f]{{4}}$') {{
                    [Console]::Error.WriteLine("Variable `$$VarName contains disallowed [char] cast: $($el.Extent.Text)")
                    exit 3
                }}
                $cp = [int]$arg.Value
                if ($cp -lt 0 -or $cp -gt 0xFFFF -or ($cp -ge 0xD800 -and $cp -le 0xDFFF)) {{
                    [Console]::Error.WriteLine("Variable `$$VarName contains invalid BMP code point: $($el.Extent.Text)")
                    exit 3
                }}
                [void]$sb.Append([char]$cp)
            }} elseif ($el -is [System.Management.Automation.Language.InvokeMemberExpressionAst] -and $el.Static -and $el.Expression -is [System.Management.Automation.Language.TypeExpressionAst] -and $el.Expression.TypeName.FullName -ieq 'char' -and $el.Member -is [System.Management.Automation.Language.StringConstantExpressionAst] -and $el.Member.Value -ieq 'ConvertFromUtf32' -and $el.Arguments.Count -eq 1) {{
                $arg = $el.Arguments[0]
                if ($arg -isnot [System.Management.Automation.Language.ConstantExpressionAst] -or $arg.Extent.Text -notmatch '^0[xX][0-9A-Fa-f]+$') {{
                    [Console]::Error.WriteLine("Variable `$$VarName contains disallowed ConvertFromUtf32 argument: $($el.Extent.Text)")
                    exit 3
                }}
                $cp = [int]$arg.Value
                if ($cp -lt 0x10000 -or $cp -gt 0x10FFFF) {{
                    [Console]::Error.WriteLine("Variable `$$VarName contains out-of-range non-BMP code point: $($el.Extent.Text)")
                    exit 3
                }}
                [void]$sb.Append([char]::ConvertFromUtf32($cp))
            }} else {{
                [Console]::Error.WriteLine("Variable `$$VarName contains disallowed -join element: $($el.GetType().Name) '$($el.Extent.Text)'")
                exit 3
            }}
        }}
        return $sb.ToString()
    }}
    [Console]::Error.WriteLine("Variable `$$VarName is not a whitelisted single-quoted string or -join @(...) literal")
    exit 3
}}

$wanted = @({names_array})
$found = @{{}}
$assignments = $ast.FindAll({{ param($node) $node -is [System.Management.Automation.Language.AssignmentStatementAst] }}, $true)
foreach ($a in $assignments) {{
    if ($a.Left -is [System.Management.Automation.Language.VariableExpressionAst]) {{
        $varName = $a.Left.VariablePath.UserPath
        if ($wanted -contains $varName) {{
            $found[$varName] = Read-SafeStringExpr -Expr $a.Right.Expression -VarName $varName
        }}
    }}
}}
$json = $found | ConvertTo-Json -Compress
[Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($json))
"""
    import base64
    import json
    import tempfile

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".ps1", encoding="utf-8", delete=False
    ) as fh:
        fh.write(script)
        script_path = fh.name
    try:
        env = os.environ.copy()
        env["AI_NEWS_AGENT_TEST_SCRIPT_PATH"] = script_path
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                driver,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
            check=False,
        )
    finally:
        Path(script_path).unlink(missing_ok=True)

    assert proc.returncode == 0, (
        f"PowerShell parse/extract failed (rc={proc.returncode})\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    decoded = base64.b64decode(proc.stdout.strip()).decode("utf-8")
    return json.loads(decoded)


def _split_windows_cmdline(cmdline: str) -> list[str]:
    """Split a Windows command line using CommandLineToArgvW."""
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]

    argc = ctypes.c_int(0)
    argv_ptr = shell32.CommandLineToArgvW(cmdline, ctypes.byref(argc))
    if not argv_ptr:
        raise OSError(f"CommandLineToArgvW failed with error {ctypes.get_last_error()}")
    try:
        return [argv_ptr[i] for i in range(argc.value)]
    finally:
        kernel32.LocalFree(argv_ptr)


def test_package_reexport_and_constants() -> None:
    assert exported_generate_setup_script is generate_setup_script
    assert DEFAULT_TASK_NAME == "AI News Agent Scheduled Digest"
    assert TASK_PATH == "\\"
    assert TASK_MARKER == "[ai-news-agent:scheduled-digest:v1]"


def test_script_contains_required_task_contract_and_pure_ascii_template() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB)

    # Pure ASCII for default ASCII inputs so PS 5.1 reads cleanly without a BOM.
    assert script.isascii()

    # Principal & trigger & settings contract
    assert "Interactive" in script
    assert "Limited" in script
    assert "StartWhenAvailable" in script
    assert "-WakeToRun" not in script
    assert "WakeToRun" in script
    assert "New-TimeSpan -Minutes 30" in script
    assert "New-TimeSpan -Minutes 15" in script
    assert "AllowStartIfOnBatteries" in script
    assert "DontStopIfGoingOnBatteries" in script
    assert "IgnoreNew" in script
    assert "WorkingDirectory" in script
    assert TASK_MARKER in script
    assert "scheduled-run --db-path" in script

    # Ownership recognition & compare/update/refuse behavior
    assert "Get-ScheduledTask" in script
    assert "Register-ScheduledTask" in script
    assert "Read-Host" in script
    assert "SecurityIdentifier" in script
    assert "XmlConvert" in script
    assert "MSFT_TaskTimeTrigger" in script
    assert "MSFT_TaskExecAction" in script
    assert "Indefinite" in script


def test_python_interpreter_uses_module_invocation() -> None:
    for py_exe in (
        r"C:\Python311\python.exe",
        r"C:\Python311\pythonw.exe",
        r"C:\Python311\python3.exe",
    ):
        script = generate_setup_script(py_exe, DEFAULT_CWD, DEFAULT_DB)
        extracted = _parse_ps_and_extract_vars(script, ("Executable", "Argument"))
        assert extracted["Executable"] == py_exe
        assert extracted["Argument"].startswith("-m ai_news_agent.cli scheduled-run --db-path ")


def test_non_python_executable_invokes_scheduled_run_directly() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB)
    extracted = _parse_ps_and_extract_vars(
        script, ("TaskName", "TaskPath", "Executable", "WorkingDirectory", "Argument", "Description")
    )
    assert extracted["TaskName"] == DEFAULT_TASK_NAME
    assert extracted["TaskPath"] == TASK_PATH
    assert extracted["Executable"] == DEFAULT_EXE
    assert extracted["WorkingDirectory"] == DEFAULT_CWD
    assert extracted["Argument"].startswith("scheduled-run --db-path ")
    assert "-m ai_news_agent.cli" not in extracted["Argument"]
    assert TASK_MARKER in extracted["Description"]


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("executable", ""),
        ("executable", "   "),
        ("executable", "ai-news-agent.exe"),
        ("executable", r".\venv\Scripts\ai-news-agent.exe"),
        ("executable", r"\venv\Scripts\ai-news-agent.exe"),
        ("executable", r"C:relative\ai-news-agent.exe"),
        ("executable", "C:\\app\\ai-news-agent.exe\nWrite-Host pwn"),
        ("executable", "C:\\app\\ai-news-agent.exe\x00"),
        ("working_directory", ""),
        ("working_directory", "relative\\dir"),
        ("working_directory", r"\drive-relative"),
        ("working_directory", "C:\\app\r\n"),
        ("db_path", ""),
        ("db_path", "digest.sqlite"),
        ("db_path", r"\digest.sqlite"),
        ("db_path", "C:\\data\\digest.sqlite\x7f"),
        ("task_name", ""),
        ("task_name", "   "),
        ("task_name", r"folder\task"),
        ("task_name", "folder/task"),
        ("task_name", "bad\ntask"),
    ],
)
def test_validation_rejects_invalid_inputs(field: str, bad_value: str) -> None:
    kwargs = {
        "executable": DEFAULT_EXE,
        "working_directory": DEFAULT_CWD,
        "db_path": DEFAULT_DB,
        "task_name": DEFAULT_TASK_NAME,
    }
    kwargs[field] = bad_value
    with pytest.raises(ValueError):
        generate_setup_script(**kwargs)


@pytest.mark.parametrize(
    "label",
    [
        "spaces",
        "single_and_double_quotes",
        "unicode_curly_quotes",
        "dollar_and_subexpr",
        "backticks_and_metachars",
        "trailing_backslash",
        "embedded_flag_injection",
    ],
)
def test_adversarial_paths_parse_cleanly_and_cannot_inject_command(
    label: str, tmp_path: Path
) -> None:
    cases = {
        "spaces": (
            r"C:\Program Files\My Agent\ai-news-agent.exe",
            r"C:\Users\Alice Smith\My Projects\agent dir",
            str(tmp_path / "dir with spaces" / "my digest.sqlite"),
        ),
        "single_and_double_quotes": (
            r"C:\Apps\O'Brien's Agent\ai-news-agent.exe",
            r"C:\Apps\O'Brien " + '"quoted"' + r"\work",
            r"C:\Data\O'Brien " + '"x"' + r"\digest.sqlite",
        ),
        "unicode_curly_quotes": (
            "C:\\Apps\\O\u2018Brien\u2019s\u201aAgent\u201b\\ai-news-agent.exe",
            "C:\\Work\\Bob\u2019s Dir",
            "C:\\Data\\Bob\u2019s digest.sqlite",
        ),
        "dollar_and_subexpr": (
            r"C:\Apps\$env:TEMP\$(calc)\ai-news-agent.exe",
            r"C:\Work\$HOME\$(Get-Date)",
            r"C:\Data\$env:API_KEY\$(calc).sqlite",
        ),
        "backticks_and_metachars": (
            r"C:\Apps\a`nb;calc|whoami&echo %PATH%\ai-news-agent.exe",
            r"C:\Work\a`tb;calc|whoami&%PATH%",
            r"C:\Data\a`nb;calc|whoami&%PATH%\digest.sqlite",
        ),
        "trailing_backslash": (
            r"C:\Apps\Agent\ai-news-agent.exe",
            r"C:\Work\Dir\\",
            r'C:\Data\weird\"path\\',
        ),
        "embedded_flag_injection": (
            r"C:\Apps\Agent\ai-news-agent.exe",
            r"C:\Work\Dir",
            r'C:\Data\a.sqlite" --fake --db-path "C:\Evil.sqlite',
        ),
    }
    exe, cwd, db = cases[label]
    script = generate_setup_script(exe, cwd, db)

    extracted = _parse_ps_and_extract_vars(
        script, ("Executable", "WorkingDirectory", "Argument")
    )
    assert extracted["Executable"] == exe
    assert extracted["WorkingDirectory"] == cwd

    # Verify Windows CommandLineToArgvW parses the argument back to the exact db_path.
    argv = _split_windows_cmdline(f"app.exe {extracted['Argument']}")
    assert argv == ["app.exe", "scheduled-run", "--db-path", db]

    # When db_path is a real file on disk, also verify cli.build_arg_parser accepts it cleanly.
    if label == "spaces":
        db_file = Path(db)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        db_file.write_bytes(b"")
        parser = build_arg_parser()
        ns = parser.parse_args(argv[1:])
        assert ns.command == "scheduled-run"
        assert ns.db_path == db_file.resolve()


def test_script_contains_no_env_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinels = {
        "OPENAI_API_KEY": "sk-sentinel-openai-987654321",
        "AI_NEWS_AGENT_ACCESS_TOKEN": "tok-sentinel-access-123456789",
        "AI_NEWS_AGENT_SECRET_KEY": "fernet-sentinel-secret-abcdef",
        "GITHUB_TOKEN": "ghp_sentinel_token_xyz",
        "HUGGINGFACE_TOKEN": "hf_sentinel_token_xyz",
        "ZHIHU_ACCESS_SECRET": "zhihu-sentinel-secret-xyz",
        "BILIBILI_SESSDATA": "bili-sentinel-sess-xyz",
    }
    for key, val in sentinels.items():
        monkeypatch.setenv(key, val)

    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB)
    for key, val in sentinels.items():
        assert val not in script, f"Secret value for {key} leaked into setup script"
    # Script must not read secrets from environment either.
    assert not re.search(r"\$env:", script, re.IGNORECASE)


def _run_stubbed_script(
    script: str,
    *,
    existing_setup_ps: str,
    read_host_reply: str = "",
) -> str:
    """Run the generated script against in-memory Task Scheduler stubs."""
    import tempfile

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".ps1", encoding="utf-8", delete=False
    ) as fh:
        fh.write(script)
        script_path = fh.name

    harness = f"""
$ErrorActionPreference = 'Stop'
Import-Module ScheduledTasks -ErrorAction Stop
$global:RecordedCalls = @()
$global:ExistingTask = $null
$global:ReadHostReply = {_ps_quote(read_host_reply)}

function global:Get-ScheduledTask {{
    param(
        [string]$TaskName,
        [string]$TaskPath,
        $ErrorAction
    )
    $global:RecordedCalls += "GET:$TaskPath$TaskName"
    return $global:ExistingTask
}}

function global:Register-ScheduledTask {{
    param(
        [string]$TaskName,
        [string]$TaskPath,
        $Action,
        $Trigger,
        $Principal,
        $Settings,
        [string]$Description,
        [switch]$Force
    )
    $global:RecordedCalls += "REG:force=$($Force.IsPresent):$TaskPath$TaskName"
    return [pscustomobject]@{{ TaskName = $TaskName; TaskPath = $TaskPath }}
}}

function global:Read-Host {{
    param([string]$Prompt)
    $global:RecordedCalls += "PROMPT:$Prompt"
    return $global:ReadHostReply
}}

$getCmd = Get-Command Get-ScheduledTask
$regCmd = Get-Command Register-ScheduledTask
if ($getCmd.CommandType -ne 'Function' -or -not [string]::IsNullOrEmpty($getCmd.ModuleName)) {{
    throw "Safety check failed: Get-ScheduledTask is not stubbed ($($getCmd.CommandType) / $($getCmd.ModuleName))"
}}
if ($regCmd.CommandType -ne 'Function' -or -not [string]::IsNullOrEmpty($regCmd.ModuleName)) {{
    throw "Safety check failed: Register-ScheduledTask is not stubbed ($($regCmd.CommandType) / $($regCmd.ModuleName))"
}}

{existing_setup_ps}

$global:LASTEXITCODE = 0
$output = & {_ps_quote(script_path)} 2>&1 | Out-String
$exitCode = [int]$global:LASTEXITCODE
Write-Output "___EXIT___:$exitCode"
Write-Output "___CALLS___:$($global:RecordedCalls -join ';')"
Write-Output "___OUTPUT___:"
Write-Output $output
"""
    try:
        proc = _run_ps(harness, timeout=30)
    finally:
        Path(script_path).unlink(missing_ok=True)

    assert proc.returncode == 0, (
        f"Harness itself failed (rc={proc.returncode})\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return proc.stdout


def _extract_harness_parts(stdout: str) -> tuple[int, list[str], str]:
    exit_match = re.search(r"^___EXIT___:(\d+)\s*$", stdout, re.MULTILINE)
    calls_match = re.search(r"^___CALLS___:(.*)$", stdout, re.MULTILINE)
    output_idx = stdout.find("___OUTPUT___:")
    assert exit_match is not None, f"Missing exit marker in:\n{stdout}"
    assert calls_match is not None, f"Missing calls marker in:\n{stdout}"
    assert output_idx >= 0, f"Missing output marker in:\n{stdout}"
    exit_code = int(exit_match.group(1))
    calls = [c for c in calls_match.group(1).strip().split(";") if c]
    body = stdout[output_idx + len("___OUTPUT___:") :].strip()
    return exit_code, calls, body


def _make_matching_task_ps(
    *,
    task_name: str = STUB_TASK_NAME,
    exe: str = DEFAULT_EXE,
    cwd: str = DEFAULT_CWD,
    db: str = DEFAULT_DB,
    use_short_user: bool = False,
    start_date_offset_days: int = -7,
    description_override: str | None = None,
    exec_limit_minutes: int = 30,
    wake_to_run: bool = False,
    run_only_if_network_available: bool = False,
) -> str:
    arg = f'scheduled-run --db-path "{db}"'
    desc = (
        description_override
        if description_override is not None
        else f"Runs ai-news-agent scheduled-run every 15 minutes for daily digest delivery. {TASK_MARKER}"
    )
    user_expr = (
        "([System.Security.Principal.WindowsIdentity]::GetCurrent().Name -split '\\\\')[-1]"
        if use_short_user
        else "[System.Security.Principal.WindowsIdentity]::GetCurrent().Name"
    )
    wake_flag = " -WakeToRun" if wake_to_run else ""
    net_flag = " -RunOnlyIfNetworkAvailable" if run_only_if_network_available else ""
    return f"""
$global:ExistingTask = [pscustomobject]@{{
    TaskName    = {_ps_quote(task_name)}
    TaskPath    = {_ps_quote(TASK_PATH)}
    Description = {_ps_quote(desc)}
    Principal   = (New-ScheduledTaskPrincipal -UserId ({user_expr}) -LogonType Interactive -RunLevel Limited)
    Triggers    = @(New-ScheduledTaskTrigger -Once -At ((Get-Date).Date.AddDays({start_date_offset_days})) -RepetitionInterval (New-TimeSpan -Minutes 15))
    Actions     = @(New-ScheduledTaskAction -Execute {_ps_quote(exe)} -Argument {_ps_quote(arg)} -WorkingDirectory {_ps_quote(cwd)})
    Settings    = (New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes {exec_limit_minutes}) -MultipleInstances IgnoreNew{wake_flag}{net_flag})
}}
"""


def test_stubbed_runtime_fresh_install_registers_without_force() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    stdout = _run_stubbed_script(script, existing_setup_ps="$global:ExistingTask = $null")
    exit_code, calls, _ = _extract_harness_parts(stdout)
    assert exit_code == 0
    assert calls == [
        f"GET:{TASK_PATH}{STUB_TASK_NAME}",
        f"REG:force=False:{TASK_PATH}{STUB_TASK_NAME}",
    ]


def test_stubbed_runtime_identical_task_does_nothing_even_with_short_user_and_old_start_date() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    stdout = _run_stubbed_script(
        script,
        existing_setup_ps=_make_matching_task_ps(
            use_short_user=True, start_date_offset_days=-30
        ),
    )
    exit_code, calls, body = _extract_harness_parts(stdout)
    assert exit_code == 0
    assert calls == [f"GET:{TASK_PATH}{STUB_TASK_NAME}"]
    assert "up to date" in body.lower()


def test_stubbed_runtime_diff_declined_shows_diff_and_does_not_update() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    stdout = _run_stubbed_script(
        script,
        existing_setup_ps=_make_matching_task_ps(exec_limit_minutes=60, wake_to_run=True),
        read_host_reply="n",
    )
    exit_code, calls, body = _extract_harness_parts(stdout)
    assert exit_code == 0
    assert any(c.startswith("PROMPT:") for c in calls)
    assert not any(c.startswith("REG:") for c in calls)
    assert "ExecutionTimeLimit" in body
    assert "WakeToRun" in body
    assert "cancelled" in body.lower()


def test_stubbed_runtime_diff_confirmed_shows_diff_and_updates_with_force() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    stdout = _run_stubbed_script(
        script,
        existing_setup_ps=_make_matching_task_ps(cwd=r"C:\Old\Dir"),
        read_host_reply="Yes",
    )
    exit_code, calls, body = _extract_harness_parts(stdout)
    assert exit_code == 0
    assert any(c.startswith("PROMPT:") for c in calls)
    assert f"REG:force=True:{TASK_PATH}{STUB_TASK_NAME}" in calls
    assert "WorkingDirectory" in body
    assert r"C:\Old\Dir" in body
    assert DEFAULT_CWD in body


def test_stubbed_runtime_unrelated_task_refused_without_modification() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    stdout = _run_stubbed_script(
        script,
        existing_setup_ps=_make_matching_task_ps(description_override="Some unrelated user task"),
    )
    exit_code, calls, body = _extract_harness_parts(stdout)
    assert exit_code == 1
    assert calls == [f"GET:{TASK_PATH}{STUB_TASK_NAME}"]
    assert "refus" in body.lower()
    assert STUB_TASK_NAME in body
    assert TASK_MARKER in body


def test_readme_documents_windows_setup_removal_and_failures() -> None:
    readme = README_PATH.read_text(encoding="utf-8")
    assert "### Scheduled Digest Delivery (Windows)" in readme
    assert "Unregister-ScheduledTask -TaskName 'AI News Agent Scheduled Digest'" in readme
    assert "taskschd.msc" in readme
    assert "logs/ai-news-agent.log" in readme
    assert "accepted by provider" in readme
    assert "--dry-run" in readme
    assert "Linux/macOS scheduling" in readme
    assert "- **Out of scope:** Scheduled runs" not in readme


NON_ASCII_CASES: dict[str, tuple[str, str, str, str]] = {
    "bmp_cjk": (
        "AI Digest 张伟",
        r"C:\Users\张伟\Apps\ai-news-agent.exe",
        r"C:\Users\张伟\Work",
        r"C:\Users\张伟\data\digest.sqlite",
    ),
    "gb2312_quote_breakout": (
        "李塯; Write-Output INJECTED #",
        r"C:\李塯; Write-Output INJECTED #\ai-news-agent.exe",
        r"C:\李塯; Write-Output INJECTED #\work",
        r"C:\李塯; Write-Output INJECTED #\digest.sqlite",
    ),
    "unicode_curly_quotes": (
        "O\u2018Brien\u2019s\u201aDigest\u201b",
        "C:\\Apps\\O\u2018Brien\u2019s\u201aAgent\u201b\\ai-news-agent.exe",
        "C:\\Work\\Bob\u2019s Dir",
        "C:\\Data\\Bob\u2019s digest.sqlite",
    ),
    "unicode_line_separators": (
        "Digest\u2028Line\u2029Sep",
        "C:\\Apps\\a\u2028b\u2029c\\ai-news-agent.exe",
        "C:\\Work\\a\u2028b\u2029c",
        "C:\\Data\\a\u2028b\u2029c\\digest.sqlite",
    ),
    "non_bmp_surrogate_pairs": (
        "Digest 🚀 𠮷",
        "C:\\Users\\🚀𠮷\\ai-news-agent.exe",
        "C:\\Work\\🚀𠮷",
        "C:\\Data\\🚀𠮷\\digest.sqlite",
    ),
    "combined_non_ascii_and_metachars": (
        "张'\"$env:TEMP$(calc)`x;|&\\%🚀".replace("\\", ""),
        "C:\\Users\\张伟\\O'Brien \"$env:TEMP\" $(calc)`a;|&\\%🚀𠮷\\ai-news-agent.exe",
        "C:\\Work\\李塯'\"$env:TEMP$(calc)`b;|&\\%\u2019\u2028\u2029🚀",
        "C:\\Data\\张伟'\"$env:TEMP$(calc)`c;|&\\%🚀𠮷\\digest.sqlite",
    ),
    "single_char_non_ascii_task_name": (
        "张",
        DEFAULT_EXE,
        DEFAULT_CWD,
        DEFAULT_DB,
    ),
}


@pytest.mark.parametrize("label", list(NON_ASCII_CASES.keys()))
def test_non_ascii_script_is_pure_ascii_and_parses_with_strict_whitelist(label: str) -> None:
    task_name, exe, cwd, db = NON_ASCII_CASES[label]
    script = generate_setup_script(exe, cwd, db, task_name=task_name)

    assert script.isascii(), f"Generated script for {label} contains non-ASCII characters"

    extracted = _parse_ps_and_extract_vars(
        script, ("TaskName", "Executable", "WorkingDirectory", "Argument")
    )
    assert extracted["TaskName"] == task_name
    assert extracted["Executable"] == exe
    assert extracted["WorkingDirectory"] == cwd
    argv = _split_windows_cmdline(f"app.exe {extracted['Argument']}")
    assert argv == ["app.exe", "scheduled-run", "--db-path", db]


@pytest.mark.parametrize(
    "label",
    [
        "bmp_cjk",
        "gb2312_quote_breakout",
        "unicode_curly_quotes",
        "unicode_line_separators",
        "non_bmp_surrogate_pairs",
        "combined_non_ascii_and_metachars",
        "single_char_non_ascii_task_name",
    ],
)
def test_bomless_ps1_variable_assignments_execute_safely_without_injection(label: str) -> None:
    import base64
    import json
    import tempfile

    task_name, exe, cwd, db = NON_ASCII_CASES[label]
    script = generate_setup_script(exe, cwd, db, task_name=task_name)

    # Extract only header + variable assignment block (through $WorkingDirectory) so we can
    # execute the exact generated BOM-less bytes directly via powershell.exe -File.
    marker = "function Get-SafeProperty"
    idx = script.find(marker)
    assert idx > 0
    prefix = script[:idx]
    dump_ps = (
        "$payload = [ordered]@{\n"
        "    TaskName = $TaskName\n"
        "    Executable = $Executable\n"
        "    WorkingDirectory = $WorkingDirectory\n"
        "    Argument = $Argument\n"
        "} | ConvertTo-Json -Compress\n"
        "Write-Output ('___B64___:' + [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($payload)))\n"
    )
    with tempfile.NamedTemporaryFile(suffix=".ps1", delete=False) as fh:
        raw_bytes = (prefix + dump_ps).encode("utf-8")
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        fh.write(raw_bytes)
        script_path = Path(fh.name)

    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    finally:
        script_path.unlink(missing_ok=True)

    assert "INJECTED" not in proc.stdout, f"Injection appeared in stdout:\n{proc.stdout}"
    assert "INJECTED" not in proc.stderr, f"Injection appeared in stderr:\n{proc.stderr}"
    assert proc.returncode == 0, f"rc={proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    match = re.search(r"^___B64___:([A-Za-z0-9+/=]+)\s*$", proc.stdout, re.MULTILINE)
    assert match is not None, f"Missing base64 payload in stdout:\n{proc.stdout}"
    data = json.loads(base64.b64decode(match.group(1)).decode("utf-8"))
    assert data["TaskName"] == task_name
    assert data["Executable"] == exe
    assert data["WorkingDirectory"] == cwd
    argv = _split_windows_cmdline(f"app.exe {data['Argument']}")
    assert argv == ["app.exe", "scheduled-run", "--db-path", db]


def test_bomless_full_script_stubbed_harness_preserves_non_ascii_action_and_name() -> None:
    import base64
    import json
    import tempfile

    task_name, exe, cwd, db = NON_ASCII_CASES["combined_non_ascii_and_metachars"]
    script = generate_setup_script(exe, cwd, db, task_name=task_name)

    with tempfile.NamedTemporaryFile(suffix=".ps1", delete=False) as fh:
        raw_bytes = script.encode("utf-8")
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        fh.write(raw_bytes)
        script_path = Path(fh.name)

    harness = f"""
$ErrorActionPreference = 'Stop'
Import-Module ScheduledTasks -ErrorAction Stop
$global:RecordedCalls = @()
$global:CapturedTask = $null

function global:Get-ScheduledTask {{
    param([string]$TaskName, [string]$TaskPath, $ErrorAction)
    $global:RecordedCalls += "GET:$TaskPath$TaskName"
    return $null
}}

function global:Register-ScheduledTask {{
    param(
        [string]$TaskName,
        [string]$TaskPath,
        $Action,
        $Trigger,
        $Principal,
        $Settings,
        [string]$Description,
        [switch]$Force
    )
    $global:RecordedCalls += "REG:force=$($Force.IsPresent)"
    $payload = [ordered]@{{
        TaskName = $TaskName
        Execute = $Action.Execute
        Arguments = $Action.Arguments
        WorkingDirectory = $Action.WorkingDirectory
    }} | ConvertTo-Json -Compress
    $global:CapturedTask = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($payload))
    return [pscustomobject]@{{ TaskName = $TaskName; TaskPath = $TaskPath }}
}}

$getCmd = Get-Command Get-ScheduledTask
$regCmd = Get-Command Register-ScheduledTask
if ($getCmd.CommandType -ne 'Function' -or -not [string]::IsNullOrEmpty($getCmd.ModuleName)) {{
    throw "Safety check failed: Get-ScheduledTask is not stubbed ($($getCmd.CommandType) / $($getCmd.ModuleName))"
}}
if ($regCmd.CommandType -ne 'Function' -or -not [string]::IsNullOrEmpty($regCmd.ModuleName)) {{
    throw "Safety check failed: Register-ScheduledTask is not stubbed ($($regCmd.CommandType) / $($regCmd.ModuleName))"
}}

$global:LASTEXITCODE = 0
$output = & {_ps_quote(str(script_path))} 2>&1 | Out-String
$exitCode = [int]$global:LASTEXITCODE
Write-Output "___EXIT___:$exitCode"
Write-Output "___CALLS___:$($global:RecordedCalls -join ';')"
Write-Output "___CAPTURED___:$($global:CapturedTask)"
Write-Output "___OUTPUT___:"
Write-Output $output
"""
    try:
        proc = _run_ps(harness, timeout=30)
    finally:
        script_path.unlink(missing_ok=True)

    assert "INJECTED" not in proc.stdout
    assert "INJECTED" not in proc.stderr
    assert proc.returncode == 0, f"Harness failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    exit_code, _, _ = _extract_harness_parts(proc.stdout)
    assert exit_code == 0
    cap_match = re.search(r"^___CAPTURED___:([A-Za-z0-9+/=]+)\s*$", proc.stdout, re.MULTILINE)
    assert cap_match is not None, f"Missing captured payload:\n{proc.stdout}"
    captured = json.loads(base64.b64decode(cap_match.group(1)).decode("utf-8"))
    assert captured["TaskName"] == task_name
    assert captured["Execute"] == exe
    assert captured["WorkingDirectory"] == cwd
    argv = _split_windows_cmdline(f"app.exe {captured['Arguments']}")
    assert argv == ["app.exe", "scheduled-run", "--db-path", db]


@pytest.mark.parametrize("bad_surrogate", ["\ud800", "\udfff"])
@pytest.mark.parametrize("field", ["executable", "working_directory", "db_path", "task_name"])
def test_validation_rejects_lone_surrogates(field: str, bad_surrogate: str) -> None:
    kwargs = {
        "executable": DEFAULT_EXE,
        "working_directory": DEFAULT_CWD,
        "db_path": DEFAULT_DB,
        "task_name": DEFAULT_TASK_NAME,
    }
    if field == "task_name":
        kwargs[field] = f"task{bad_surrogate}name"
    else:
        kwargs[field] = f"C:\\dir\\{bad_surrogate}\\file"
    with pytest.raises(ValueError, match="surrogate"):
        generate_setup_script(**kwargs)


def _make_task_with_start_boundary_ps(start_boundary_expr: str) -> str:
    """Build a matching existing task with an explicit StartBoundary expression."""
    arg = f'scheduled-run --db-path "{DEFAULT_DB}"'
    desc = f"Runs ai-news-agent scheduled-run every 15 minutes for daily digest delivery. {TASK_MARKER}"
    return f"""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 15)
$trigger.StartBoundary = {start_boundary_expr}
$global:ExistingTask = [pscustomobject]@{{
    TaskName    = {_ps_quote(STUB_TASK_NAME)}
    TaskPath    = {_ps_quote(TASK_PATH)}
    Description = {_ps_quote(desc)}
    Principal   = (New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited)
    Triggers    = @($trigger)
    Actions     = @(New-ScheduledTaskAction -Execute {_ps_quote(DEFAULT_EXE)} -Argument {_ps_quote(arg)} -WorkingDirectory {_ps_quote(DEFAULT_CWD)})
    Settings    = (New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew)
}}
"""


@pytest.mark.parametrize(
    "label,start_expr",
    [
        ("plus_30_days_utc", "[DateTimeOffset]::UtcNow.AddDays(30).ToString('yyyy-MM-ddTHH:mm:ssZ')"),
        ("plus_30_minutes_now", "[DateTimeOffset]::Now.AddMinutes(30).ToString('o')"),
        ("floating_local_plus_30_days", "(Get-Date).AddDays(30).ToString('yyyy-MM-ddTHH:mm:ss')"),
    ],
)
def test_stubbed_runtime_future_start_boundary_prompts_and_respects_reply(
    label: str, start_expr: str
) -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    setup_ps = _make_task_with_start_boundary_ps(start_expr)

    # Declined -> prompt shown, diff shows Future, no registration
    stdout_no = _run_stubbed_script(script, existing_setup_ps=setup_ps, read_host_reply="n")
    exit_no, calls_no, body_no = _extract_harness_parts(stdout_no)
    assert exit_no == 0
    assert any(c.startswith("PROMPT:") for c in calls_no), f"{label} did not prompt:\n{body_no}"
    assert not any(c.startswith("REG:") for c in calls_no), f"{label} registered after 'n':\n{calls_no}"
    assert "TriggerStartBoundary" in body_no
    assert "Future" in body_no
    assert "Active (<= now)" in body_no

    # Confirmed -> updates with -Force
    stdout_yes = _run_stubbed_script(script, existing_setup_ps=setup_ps, read_host_reply="y")
    exit_yes, calls_yes, body_yes = _extract_harness_parts(stdout_yes)
    assert exit_yes == 0
    assert any(c.startswith("PROMPT:") for c in calls_yes)
    assert f"REG:force=True:{TASK_PATH}{STUB_TASK_NAME}" in calls_yes
    assert "TriggerStartBoundary" in body_yes


@pytest.mark.parametrize(
    "start_expr,expected_marker",
    [
        ("''", "Missing"),
        ("$null", "Missing"),
        ("'not-a-date'", "Invalid"),
    ],
)
def test_stubbed_runtime_missing_or_invalid_start_boundary_prompts(
    start_expr: str, expected_marker: str
) -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    setup_ps = _make_task_with_start_boundary_ps(start_expr)

    stdout = _run_stubbed_script(script, existing_setup_ps=setup_ps, read_host_reply="n")
    exit_code, calls, body = _extract_harness_parts(stdout)
    assert exit_code == 0
    assert any(c.startswith("PROMPT:") for c in calls), f"Missing prompt:\n{body}"
    assert not any(c.startswith("REG:") for c in calls)
    assert "TriggerStartBoundary" in body
    assert expected_marker in body


@pytest.mark.parametrize(
    "start_expr",
    [
        "[DateTimeOffset]::UtcNow.AddDays(-30).ToString('yyyy-MM-ddTHH:mm:ssZ')",
        "(Get-Date).Date.ToString('yyyy-MM-ddTHH:mm:sszzz')",
        "(Get-Date).AddDays(-5).ToString('yyyy-MM-ddTHH:mm:ss')",
    ],
)
def test_stubbed_runtime_past_or_today_start_boundary_is_up_to_date(start_expr: str) -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    setup_ps = _make_task_with_start_boundary_ps(start_expr)

    stdout = _run_stubbed_script(script, existing_setup_ps=setup_ps)
    exit_code, calls, body = _extract_harness_parts(stdout)
    assert exit_code == 0
    assert calls == [f"GET:{TASK_PATH}{STUB_TASK_NAME}"]
    assert "up to date" in body.lower()


def test_stubbed_runtime_run_only_if_network_available_true_prompts_and_respects_reply() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    setup_ps = _make_matching_task_ps(run_only_if_network_available=True)

    # Declined -> prompt shown, diff shows True vs False, no registration
    stdout_no = _run_stubbed_script(script, existing_setup_ps=setup_ps, read_host_reply="n")
    exit_no, calls_no, body_no = _extract_harness_parts(stdout_no)
    assert exit_no == 0
    assert any(c.startswith("PROMPT:") for c in calls_no), f"Did not prompt:\n{body_no}"
    assert not any(c.startswith("REG:") for c in calls_no), f"Registered after 'n':\n{calls_no}"
    assert "RunOnlyIfNetworkAvailable" in body_no
    assert "current: True" in body_no
    assert "desired: False" in body_no
    assert "cancelled" in body_no.lower()

    # Confirmed -> updates with -Force
    stdout_yes = _run_stubbed_script(script, existing_setup_ps=setup_ps, read_host_reply="y")
    exit_yes, calls_yes, body_yes = _extract_harness_parts(stdout_yes)
    assert exit_yes == 0
    assert any(c.startswith("PROMPT:") for c in calls_yes)
    assert f"REG:force=True:{TASK_PATH}{STUB_TASK_NAME}" in calls_yes
    assert "RunOnlyIfNetworkAvailable" in body_yes
    assert "current: True" in body_yes
    assert "desired: False" in body_yes


def test_stubbed_runtime_run_only_if_network_available_false_is_up_to_date() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    setup_ps = _make_matching_task_ps(run_only_if_network_available=False)

    stdout = _run_stubbed_script(script, existing_setup_ps=setup_ps)
    exit_code, calls, body = _extract_harness_parts(stdout)
    assert exit_code == 0
    assert calls == [f"GET:{TASK_PATH}{STUB_TASK_NAME}"]
    assert "up to date" in body.lower()


def _make_task_with_random_delay_ps(random_delay_expr: str | None) -> str:
    """Build a matching existing task with an optional RandomDelay on its first trigger."""
    arg = f'scheduled-run --db-path "{DEFAULT_DB}"'
    desc = f"Runs ai-news-agent scheduled-run every 15 minutes for daily digest delivery. {TASK_MARKER}"
    delay_line = (
        f"$trigger.RandomDelay = {random_delay_expr}" if random_delay_expr is not None else ""
    )
    return f"""
$trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).Date.AddDays(-7)) -RepetitionInterval (New-TimeSpan -Minutes 15)
{delay_line}
$global:ExistingTask = [pscustomobject]@{{
    TaskName    = {_ps_quote(STUB_TASK_NAME)}
    TaskPath    = {_ps_quote(TASK_PATH)}
    Description = {_ps_quote(desc)}
    Principal   = (New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited)
    Triggers    = @($trigger)
    Actions     = @(New-ScheduledTaskAction -Execute {_ps_quote(DEFAULT_EXE)} -Argument {_ps_quote(arg)} -WorkingDirectory {_ps_quote(DEFAULT_CWD)})
    Settings    = (New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew)
}}
"""


def test_stubbed_runtime_trigger_random_delay_prompts_and_respects_reply() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    setup_ps = _make_task_with_random_delay_ps("'PT1H'")

    # Declined -> prompt shown, diff shows 01:00:00 vs '', no registration
    stdout_no = _run_stubbed_script(script, existing_setup_ps=setup_ps, read_host_reply="n")
    exit_no, calls_no, body_no = _extract_harness_parts(stdout_no)
    assert exit_no == 0
    assert any(c.startswith("PROMPT:") for c in calls_no), f"Did not prompt:\n{body_no}"
    assert not any(c.startswith("REG:") for c in calls_no), f"Registered after 'n':\n{calls_no}"
    assert "TriggerRandomDelay" in body_no
    assert "current: 01:00:00" in body_no
    assert re.search(r"^\s*desired:\s*$", body_no, re.MULTILINE), f"Expected empty desired:\n{body_no}"
    assert "cancelled" in body_no.lower()

    # Confirmed -> updates with -Force
    stdout_yes = _run_stubbed_script(script, existing_setup_ps=setup_ps, read_host_reply="y")
    exit_yes, calls_yes, body_yes = _extract_harness_parts(stdout_yes)
    assert exit_yes == 0
    assert any(c.startswith("PROMPT:") for c in calls_yes)
    assert f"REG:force=True:{TASK_PATH}{STUB_TASK_NAME}" in calls_yes
    assert "TriggerRandomDelay" in body_yes
    assert "current: 01:00:00" in body_yes
    assert re.search(r"^\s*desired:\s*$", body_yes, re.MULTILINE), f"Expected empty desired:\n{body_yes}"


def test_stubbed_runtime_trigger_random_delay_unset_is_up_to_date() -> None:
    script = generate_setup_script(DEFAULT_EXE, DEFAULT_CWD, DEFAULT_DB, task_name=STUB_TASK_NAME)
    setup_ps = _make_task_with_random_delay_ps(None)

    stdout = _run_stubbed_script(script, existing_setup_ps=setup_ps)
    exit_code, calls, body = _extract_harness_parts(stdout)
    assert exit_code == 0
    assert calls == [f"GET:{TASK_PATH}{STUB_TASK_NAME}"]
    assert "up to date" in body.lower()


def test_setup_script_filename_matches_api_router_and_readme() -> None:
    from ai_news_agent.api.routers.schedule import _SETUP_SCRIPT_FILENAME
    from ai_news_agent.scheduling.setup_script import SETUP_SCRIPT_FILENAME

    assert SETUP_SCRIPT_FILENAME == "setup-scheduled-digest.ps1"
    assert _SETUP_SCRIPT_FILENAME == SETUP_SCRIPT_FILENAME

    readme = README_PATH.read_text(encoding="utf-8")
    assert f"powershell.exe -ExecutionPolicy Bypass -File .\\{SETUP_SCRIPT_FILENAME}" in readme
    assert "setup-ai-news-agent-schedule.ps1" not in readme
