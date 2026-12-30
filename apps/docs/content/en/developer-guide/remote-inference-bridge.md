---
title: Remote inference transport bridge
description: Opt-in compressed history transport for an existing loopback OpenAI-compatible inference server.
---

`scripts/remote_inference_bridge.py` provides an optional transport between an
OpenAI-compatible client and an existing remote inference server. The inference
server receives the original request body byte for byte, including tool call
IDs, image data URLs, JSON number spelling, whitespace, and every model argument.
The bridge does not summarize history or change model context limits.

The file uses only Python's standard library and can be copied to the inference
host without installing Hermes or additional packages. Python 3.11 or newer is
recommended. Both listeners and configured upstream addresses must use loopback
IP literals. SSH carries the connection between hosts.

A pair consists of a local listener, an SSH forward of the remote bridge, and a
remote bridge beside the existing inference server. For example:

| Component | PC | Laptop |
| --- | --- | --- |
| Existing inference listener on Windows | `127.0.0.1:39795` | `127.0.0.1:39795` |
| Remote bridge listener on Windows | `127.0.0.1:39796` | `127.0.0.1:39796` |
| New SSH forward on the Mac | `127.0.0.1:39803` | `127.0.0.1:39804` |
| Local bridge listener on the Mac | `127.0.0.1:39797` | `127.0.0.1:39798` |

Start the remote bridge with the existing inference server's private key file:

```sh
python remote_inference_bridge.py remote \
  --listen 127.0.0.1:39796 \
  --upstream http://127.0.0.1:39795 \
  --api-key-file /private/path/api.key
```

Create a separate SSH local forward of remote `127.0.0.1:39796`; retain existing
forwards for rollback. For the PC example, the new forward's local port is 39803.
Run the local bridge with a private file containing the same existing key:

```sh
python scripts/remote_inference_bridge.py local \
  --listen 127.0.0.1:39797 \
  --upstream http://127.0.0.1:39803 \
  --api-key-file /private/path/api.key
```

The existing client may then use `http://127.0.0.1:39797/v1` and its existing
bearer token. For Laptop, substitute local listener 39798 and SSH forward 39804.
These commands do not create the SSH forward, change Hermes configuration, or
start the inference server. A rollback points the client back to its retained
original endpoint; cache state is expendable.

The local bridge divides the original body into 16 KiB chunks, hashes each
chunk, and gzip-compresses an envelope containing new chunks and references to
already acknowledged chunks. Identical history prefixes reuse their chunks.
An append usually changes the final chunk and adds new chunks. Edits, branching,
and compaction can change any chunks; the byte hashes ensure the remote side
reconstructs the supplied request rather than a previous conversation.

Caches are separate for each authorization identity and configured upstream
route. They are bounded by `--cache-mib` (default 256 MiB of body bytes, with an
additional entry-count bound) and `--cache-ttl` (default 900 seconds). Prompts,
images, and keys are never persisted. A restart or eviction is safe: if required
chunks are missing, the remote bridge returns a marked 409 before inference
starts. The local bridge sends one complete envelope and then stops retrying.
A 409 from the actual inference server passes through normally.

Every inference attempt is dispatched at most once. Connection errors, inference
errors, partial responses, and disconnects never trigger an inference retry.
The two relays flush response bytes immediately, including SSE, and close their
upstream sockets when the client disconnects. Cancellation closes the transport;
the inference server determines when its computation actually stops.

Regular OpenAI `POST /v1/chat/completions` and `GET /v1/models` are supported.
Other ordinary HTTP paths and methods are forwarded through the same opaque-body
transport. Model arguments are never inspected or removed. The reserved
`/health`, `/metrics`, and `/__hermes_bridge__/request` paths belong to the bridge.
WebSocket upgrades, CONNECT tunneling, and HTTP protocol upgrades are outside this
HTTP relay's contract.

`GET /health` reports listener readiness without an inference call. It does not
prove the upstream inference server is ready. `GET /metrics` requires the same
bearer key and returns numeric request counts, status counts, original and wire
request bytes, chunk hits, cache-miss retries, dispatches, and aggregate elapsed
time. It contains no request paths, headers, prompt text, or key values. Normal
HTTP request logging and exception tracebacks are disabled.

The default request-body limit is 128 MiB, configurable with `--max-body-mib`.
`--upstream-timeout` defaults to 3600 seconds to allow model loading and long
responses. All caches remain in RAM for their bounded lifetime. Gzip and chunking
add CPU work and do not guarantee a latency improvement for small requests;
measure the real route with representative repeated histories before switching
an active workflow. Token usage and context semantics at the inference server
remain unchanged.

Run the focused development checks through the repository's canonical runner:

```sh
scripts/run_tests.sh tests/scripts/test_remote_inference_bridge.py -q --file-timeout 30
```
