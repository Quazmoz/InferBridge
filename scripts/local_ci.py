"""Run the GitHub source CI gates locally so pushes do not spend Actions minutes on them.

    python scripts/local_ci.py           # before every push: JS, Ruff, script syntax, pytest
    python scripts/local_ci.py --full    # also native contract tests, API contract, browser

Use the project venv (``.venv``) so the interpreter matches the one you ship. Steps
whose tool is missing (dotnet, PowerShell, bash, Playwright) are skipped with a note.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
MOCK_ENV = {**os.environ, "OV_LLM_MOCK": "true"}
PS_PARSE = (
    "$bad=0; foreach($p in $env:LOCAL_CI_PS1 -split ';'){ $e=$null; "
    "[void][System.Management.Automation.Language.Parser]::ParseFile($p,[ref]$null,[ref]$e); "
    'foreach($x in $e){ Write-Host "${p}: $($x.Message)"; $bad=1 } }; exit $bad'
)


def run(name: str, command: list[str], **kwargs) -> None:
    print(f"\n==> {name}", flush=True)
    started = time.monotonic()
    if subprocess.run(command, cwd=ROOT, **kwargs).returncode:
        sys.exit(f"FAILED: {name}")
    print(f"    ok ({time.monotonic() - started:.0f}s)")


def skip(name: str, reason: str) -> None:
    print(f"\n--> skipped {name}: {reason}")


def script_syntax() -> None:
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    scripts = sorted(str(p) for p in (*ROOT.glob("scripts/*.ps1"), *ROOT.glob("setup/**/*.ps1")))
    if powershell:
        env = {**os.environ, "LOCAL_CI_PS1": ";".join(scripts)}
        run("PowerShell syntax", [powershell, "-NoProfile", "-Command", PS_PARSE], env=env)
    else:
        skip("PowerShell syntax", "pwsh/powershell not found")
    if os.name == "posix" and shutil.which("bash"):
        shells = ["setup.sh", "start_server.sh", *map(str, ROOT.glob("setup/linux/*.sh"))]
        run("Shell syntax", ["bash", "-n", *shells])
    else:
        skip("Shell syntax", "runs on Linux CI (linux-smoke.yml)")


def api_contract() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    out = ROOT / "build" / "local-ci"
    out.mkdir(parents=True, exist_ok=True)
    model = "tinyllama-1.1b-chat-fp16"
    with open(out / "contract-server.log", "wb") as log:
        server = subprocess.Popen(
            [PY, "-m", "app.server", "--mock", "--host", "127.0.0.1", "--port", str(port)]
            + ["--model", model, "--device", "CPU"],
            cwd=ROOT,
            env=MOCK_ENV,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            run(
                "External API contract (mock server)",
                [PY, "scripts/validate_api_contract.py", "--base-url", f"http://127.0.0.1:{port}"]
                + ["--profile", "full", "--model", model, "--device", "CPU", "--expect-mock"]
                + ["--include-embeddings", "--include-rerank", "--exercise-slots"]
                + ["--run-benchmark", "--exercise-lifecycle", "--load-timeout", "60"]
                + ["--timeout", "30", "--output-json", str(out / "contract-report.json")],
            )
        finally:
            server.terminate()
            server.wait(timeout=30)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--full", action="store_true", help="add native, contract, browser")
    parser.add_argument("pytest_args", nargs="*", help="extra arguments passed to pytest")
    args = parser.parse_args()

    started = time.monotonic()
    run("Embedded browser JavaScript", [PY, "scripts/check_injected_javascript.py"])
    run("Ruff lint", [PY, "-m", "ruff", "check", "."])
    run("Ruff format", [PY, "-m", "ruff", "format", "--check", "."])
    script_syntax()
    run("Pytest (mock mode)", [PY, "-m", "pytest", *args.pytest_args], env=MOCK_ENV)

    if args.full:
        dotnet = shutil.which("dotnet")
        sdks = dotnet and subprocess.run([dotnet, "--list-sdks"], capture_output=True, text=True)
        if sdks and sdks.stdout.strip():
            project = "windows-native/InferBridge.Native.ContractTests/InferBridge.Native.ContractTests.csproj"
            run("Native contract tests", [dotnet, "run", "--project", project, "-c", "Release"])
        else:
            skip("Native contract tests", ".NET 10 SDK not found")
        api_contract()
        if importlib.util.find_spec("playwright"):
            run("Chromium behavior", [PY, "-m", "pytest", "browser_tests", "-q"], env=MOCK_ENV)
        else:
            skip("Chromium behavior", 'pip install -e ".[browser]" and playwright install chromium')

    print(f"\nAll local gates passed in {time.monotonic() - started:.0f}s.")


if __name__ == "__main__":
    main()
