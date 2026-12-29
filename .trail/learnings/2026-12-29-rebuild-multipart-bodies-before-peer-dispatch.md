---
title: Rebuild multipart bodies before peer dispatch
date: 2026-12-29
branch: dev
scope: repo
status: active
src: agent
touches:
  - app/cluster.py
  - tests/test_cluster.py
---

## Decided

When FastAPI has parsed `File`/`Form` parameters, the cluster dependency cannot
forward the consumed raw request body. Rebuild multipart fields and files from
`request.form()`, materialize the encoded body before sending with HTTPX's
`AsyncClient`, and rewind each uploaded file so local fallback can still use it.

## Tried and ruled out

Reading `request.body()` after form parsing loses the original body. Sending
HTTPX's multipart stream directly through `AsyncClient` fails because it is a
synchronous stream; passing form fields as a list of pairs is also interpreted
as a raw iterator rather than multipart fields. Use a mapping for scalar fields
and send the materialized bytes with the generated boundary.

## Watch out

JSON-only peer-forwarding tests do not cover multipart reconstruction. Exercise
the actual multipart endpoint through a paired peer, including file content and
the response from the peer, so stream and boundary regressions are caught.
