---
title: Imported INT4 IR derives its NPU profile from NNCF rt_info
author: Quinn
date: 2026-12-28
branch: dev
id: l-5a91d4e6
scope: repo
status: active
---
## Decided
- `import_converted`/`adopt_managed` call `record_imported_load_profile`, which reads `<nncf><weight_compression>` (mode/group_size/ratio) from the tail of `openvino_model.xml`. Only `int4_sym`, ratio 1.0, group -1/128 gets `npu_compatible_int4`; anything else stays NPU-blocked before compilation (no device fallback).
- Imports have a synthetic `local-openvino:` source, so the "Reconvert for NPU" recovery is not offered for them.
- Header extensions must only `insertBefore` an anchor whose `parentNode === header`: at <=760px `header_overflow_ui` moves doctor/settings buttons into the overflow menu and a stale anchor throws, killing the Model Library and its Import button.

## Watch out
- Generic `OpenVINO/*-int4-ov` exports are typically `int4_asym`, group 128, ratio 0.8; the NPU compiler rejects them. Export with `--sym --ratio 1.0 --group-size -1` for NPU.
