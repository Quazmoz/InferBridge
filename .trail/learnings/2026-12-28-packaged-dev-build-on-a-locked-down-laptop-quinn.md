---
title: Building and smoke-testing the packaged dev build on a non-admin laptop
author: Quinn
date: 2026-12-28
branch: dev
id: l-4b81d0e6
scope: repo
status: active
src: agent
touches:
  - scripts/build_dev_package.ps1
  - scripts/smoke_test_packaged.ps1
  - windows-native/InferBridge.Native/BackendClient.cs
---

## Decided

`smoke_test_packaged.ps1` reads `$Process.Handle` right after `Start-Process -PassThru`. Without it, Windows PowerShell 5.1 reports a null `ExitCode` for redirected processes (CI uses pwsh and never saw this).

The native client reads `/v1/system/status` with the 1 MiB cap. With imported models that response is around 290 KB, and the 256 KiB default made Engine & devices report "Hardware scan unavailable", which disabled the library device picker.

## Watch out

Without `LongPathsEnabled`, which needs admin, the dev-package venv hits MAX_PATH. Build from a `subst` drive letter mapped to the repo, and run the script through `cmd /c "powershell -File ... > log 2>&1"`, because PS 5.1 `*>&1` under `ErrorActionPreference=Stop` turns native stderr into terminating errors. `.NET` can be installed per user with dotnet-install.ps1.

The native chat `PromptBox` caps input at 8,000 characters, about 2K English tokens. Long-prompt tests through the native UI need token-dense text, such as digits, which Qwen tokenizes one per token. UIA only exposes realized `ChatModelPicker` items, so select off-screen models with the keyboard.
