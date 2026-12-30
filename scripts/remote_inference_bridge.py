#!/usr/bin/env python3
"""Opt-in, byte-preserving gzip/history-delta bridge for loopback inference.

Run ``remote`` beside the inference server and ``local`` before an SSH forward
of that remote listener. No prompt or key is persisted or logged. This module
uses only the Python standard library and is deployable as a single file.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import select
import socket
import threading
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit


PROTOCOL_PATH = "/__hermes_bridge__/request"
MISS_HEADER = "X-Hermes-Bridge-Cache-Miss"
HOP_HEADERS = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
                         "te", "trailer", "transfer-encoding", "upgrade"})


@dataclass(frozen=True)
class BridgeConfig:
    mode: Literal["local", "remote"]
    upstream: str
    api_key: str
    max_body_bytes: int = 128 * 1024 * 1024
    cache_bytes: int = 256 * 1024 * 1024
    cache_ttl: float = 900
    upstream_timeout: float = 3600


@dataclass(frozen=True)
class EncodedRequest:
    data: bytes
    chunks: dict[str, bytes]
    chunk_hits: int
    chunk_count: int


@dataclass(frozen=True)
class DecodedRequest:
    method: str
    path: str
    headers: list[tuple[str, str]]
    body: bytes
    chunk_hits: int
    chunk_count: int


class CacheMiss(Exception):
    """Raised only before an upstream inference request can be dispatched."""

    def __init__(self, missing: list[str]):
        super().__init__("history chunks unavailable")
        self.missing = missing


class ChunkCache:
    """LRU and sliding TTL, with bytes held only in process memory."""

    def __init__(self, max_bytes: int, ttl: float):
        self.max_bytes = max_bytes
        self.ttl = ttl
        self._entries: OrderedDict[tuple[str, str], tuple[bytes, float]] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        expired = [key for key, (_body, expires) in self._entries.items() if expires <= now]
        for key in expired:
            self._bytes -= len(self._entries.pop(key)[0])
        while self._entries and (self._bytes > self.max_bytes or len(self._entries) > max(1, self.max_bytes // 128)):
            self._bytes -= len(self._entries.popitem(last=False)[1][0])

    def expire(self) -> None:
        with self._lock:
            self._prune(time.monotonic())

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0

    def contains(self, namespace: str, digest: str) -> bool:
        return self.get_many(namespace, [digest])[0] is not None

    def get_many(self, namespace: str, digests: list[str]) -> list[bytes | None]:
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            result = []
            for digest in digests:
                key = (namespace, digest)
                entry = self._entries.get(key)
                result.append(None if entry is None else entry[0])
                if entry is not None:
                    self._entries[key] = (entry[0], now + self.ttl)
                    self._entries.move_to_end(key)
            return result

    def put_many(self, namespace: str, chunks: dict[str, bytes]) -> None:
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            for digest, body in chunks.items():
                if len(body) > self.max_bytes:
                    continue
                key = (namespace, digest)
                old = self._entries.pop(key, None)
                if old is not None:
                    self._bytes -= len(old[0])
                self._entries[key] = (body, now + self.ttl)
                self._bytes += len(body)
            self._prune(now)


def _body_parts(body: bytes, max_body_bytes: int) -> list[bytes]:
    """Re-align on message boundaries after an edit shifts the remaining history."""
    size = 16384
    if len(body) <= size:
        return [body] if body else []
    marker = b'"role"'
    offsets = [0]
    while offsets[-1] < len(body):
        start = offsets[-1]
        end = min(start + size, len(body))
        # Prefer the last marker that fits, even if it straddles the cut.
        # It is only a boundary hint. No parsing or rewriting of user data.
        anchor = body.rfind(marker, start + 1, end + len(marker))
        offsets.append(anchor if anchor >= 0 else end)
        # v1 receivers cap the reference count independently of the byte limit.
        if len(offsets) - 1 > max_body_bytes // size + 1:
            return [body[start:start + size] for start in range(0, len(body), size)]
    return [body[start:end] for start, end in zip(offsets, offsets[1:])]


def encode_request(method: str, path: str, headers: list[tuple[str, str]], body: bytes,
                   cache: ChunkCache, namespace: str, *, full: bool = False,
                   max_body_bytes: int = BridgeConfig.max_body_bytes) -> EncodedRequest:
    """Chunk original bytes so numerical spelling, whitespace and Unicode survive."""
    parts = _body_parts(body, max_body_bytes)
    digests = [hashlib.sha256(part).hexdigest() for part in parts]
    chunks = dict(zip(digests, parts))
    available = cache.get_many(namespace, list(chunks)) if not full else [None] * len(chunks)
    transmitted = {digest: base64.b64encode(part).decode("ascii")
                   for (digest, part), known in zip(chunks.items(), available) if known is None}
    envelope = {"version": 1, "method": method, "path": path, "headers": headers,
                "body_chunks": digests, "chunks": transmitted, "body_bytes": len(body)}
    payload = json.dumps(envelope, separators=(",", ":")).encode()
    data = gzip.compress(payload, compresslevel=3 if len(payload) >= 16384 else 9, mtime=0)
    hits = sum(digest not in transmitted for digest in digests)
    return EncodedRequest(data, chunks, hits, len(parts))


def _unzip(data: bytes, max_bytes: int) -> bytes:
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        unpacked = stream.read(max_bytes + 1)
    if len(unpacked) > max_bytes:
        raise ValueError("compressed envelope exceeds limit")
    return unpacked


def _validate_envelope(envelope: dict, max_body: int) -> None:
    if envelope.get("version") != 1:
        raise ValueError("unsupported bridge protocol")
    path = envelope.get("path")
    method = envelope.get("method")
    if not isinstance(path, str) or not path.startswith("/") or "\r" in path or "\n" in path:
        raise ValueError("invalid request path")
    if not isinstance(method, str) or not method.isalpha() or len(method) > 16:
        raise ValueError("invalid request method")
    size = envelope.get("body_bytes")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= max_body:
        raise ValueError("invalid request size")
    refs = envelope.get("body_chunks")
    if not isinstance(refs, list) or len(refs) > (max_body // 16384) + 1:
        raise ValueError("invalid chunk references")
    if any(not isinstance(ref, str) or len(ref) != 64 for ref in refs):
        raise ValueError("invalid chunk digest")
    headers = envelope.get("headers")
    if not isinstance(headers, list) or len(headers) > 256:
        raise ValueError("invalid request headers")
    for header in headers:
        if not isinstance(header, list) or len(header) != 2:
            raise ValueError("invalid request header")
        if any(not isinstance(value, str) or "\r" in value or "\n" in value for value in header):
            raise ValueError("invalid request header")


def decode_request(data: bytes, cache: ChunkCache, namespace: str, max_body: int) -> DecodedRequest:
    envelope = json.loads(_unzip(data, max_body * 2 + 1024 * 1024))
    if not isinstance(envelope, dict):
        raise ValueError("invalid bridge envelope")
    _validate_envelope(envelope, max_body)
    supplied = envelope.get("chunks")
    if not isinstance(supplied, dict) or len(supplied) > len(envelope["body_chunks"]):
        raise ValueError("invalid supplied chunks")
    chunks = {}
    for digest, encoded in supplied.items():
        if digest not in envelope["body_chunks"] or not isinstance(encoded, str):
            raise ValueError("unexpected chunk")
        body = base64.b64decode(encoded, validate=True)
        if len(body) > 16384 or hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("chunk digest mismatch")
        chunks[digest] = body
    refs = envelope["body_chunks"]
    cached = cache.get_many(namespace, refs)
    parts = [chunks.get(digest, known) for digest, known in zip(refs, cached)]
    missing = list(dict.fromkeys(digest for digest, part in zip(refs, parts) if part is None))
    if missing:
        raise CacheMiss(missing)
    # The missing-chunk guard above proves every part is bytes.
    body = b"".join(cast(list[bytes], parts))
    if len(body) != envelope["body_bytes"]:
        raise ValueError("request size mismatch")
    cache.put_many(namespace, chunks)
    headers = [tuple(header) for header in envelope["headers"]]
    return DecodedRequest(envelope["method"], envelope["path"], headers, body,
                          sum(digest not in chunks for digest in refs), len(refs))


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._values: dict[str, int | float] = {name: 0 for name in (
            "requests", "plain_bytes", "wire_bytes", "chunk_hits", "chunk_count",
            "cache_miss_retries", "upstream_dispatches", "errors", "elapsed_seconds")}

    def add(self, **values: float) -> None:
        with self._lock:
            for key, value in values.items():
                self._values[key] = self._values.get(key, 0) + value

    def snapshot(self) -> dict[str, int | float]:
        with self._lock:
            return dict(self._values)


def _headers(headers: list[tuple[str, str]]) -> list[tuple[str, str]]:
    connection_tokens = {token.strip().lower() for key, value in headers
                         if key.lower() == "connection" for token in value.split(",")}
    forbidden = HOP_HEADERS | connection_tokens | {"host", "content-length", "expect"}
    return [(key, value) for key, value in headers if key.lower() not in forbidden]


def _namespace(auth: str, route: str, method: str, path: str) -> str:
    return hashlib.sha256(json.dumps([auth, route, method, path]).encode()).hexdigest()


def _connection(upstream: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    parsed = urlsplit(upstream)
    if parsed.scheme != "http" or parsed.hostname is None or parsed.username or parsed.query or parsed.fragment:
        raise ValueError("upstream must be a loopback http URL without credentials/query/fragment")
    if not ipaddress.ip_address(parsed.hostname).is_loopback:
        raise ValueError("upstream must use a loopback IP address")
    return http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout), parsed.path.rstrip("/")


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], config: BridgeConfig):
        if not ipaddress.ip_address(address[0]).is_loopback:
            raise ValueError("bridge listener must be loopback")
        if config.mode not in {"local", "remote"} or not config.api_key:
            raise ValueError("mode and nonempty API key are required")
        _connection(config.upstream, config.upstream_timeout)[0].close()
        self.config = config
        self.cache = ChunkCache(config.cache_bytes, config.cache_ttl)
        self.metrics = Metrics()
        super().__init__(address, BridgeHandler)

    def service_actions(self) -> None:
        self.cache.expire()

    def handle_error(self, request, client_address) -> None:
        # The stdlib default traceback may include private request details.
        self.metrics.add(errors=1)


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def _bridge_server(self) -> BridgeServer:
        return cast(BridgeServer, self.server)

    def log_message(self, format: str, *args: object) -> None:
        return

    def _json(self, status: int, data: dict, *, cache_miss: bool = False) -> None:
        body = json.dumps(data, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if cache_miss:
            self.send_header(MISS_HEADER, "1")
        self.end_headers()
        self._response_started = True
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True

    def _read_body(self) -> bytes:
        limit = self._bridge_server.config.max_body_bytes
        if self._bridge_server.config.mode == "remote":
            limit = limit * 2 + 1024 * 1024
        transfer = self.headers.get("Transfer-Encoding", "").lower()
        if transfer and transfer != "chunked":
            raise ValueError("unsupported transfer encoding")
        if transfer:
            return self._read_chunked(limit)
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= limit:
            raise ValueError("request body exceeds limit")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("incomplete request body")
        return body

    def _read_chunked(self, limit: int) -> bytes:
        parts = []
        length = 0
        while True:
            line = self.rfile.readline(128)
            size = int(line.split(b";", 1)[0].strip(), 16)
            if size < 0 or length + size > limit:
                raise ValueError("request body exceeds limit")
            if size == 0:
                self._read_trailers()
                return b"".join(parts)
            part = self.rfile.read(size)
            if len(part) != size or self.rfile.read(2) != b"\r\n":
                raise ValueError("invalid chunked body")
            parts.append(part)
            length += size

    def _read_trailers(self) -> None:
        for _index in range(256):
            line = self.rfile.readline(65537)
            if line == b"\r\n":
                return
            if not line or len(line) > 65536:
                raise ValueError("invalid request trailers")
            name, separator, value = line.decode("latin-1").rstrip("\r\n").partition(":")
            if not separator or not name or "\r" in value or "\n" in value:
                raise ValueError("invalid request trailer")
            self.headers.add_header(name, value.strip())
        raise ValueError("too many request trailers")

    def _watch_disconnect(self, sockets: list[socket.socket], done: threading.Event,
                          cancelled: threading.Event) -> None:
        while not done.is_set():
            try:
                readable, _, _ = select.select([self.connection], [], [], 0.2)
                if not readable:
                    continue
                disconnected = self.connection.recv(1, socket.MSG_PEEK) == b""
            except (OSError, ValueError):
                disconnected = not done.is_set()
            if disconnected:
                cancelled.set()
                for upstream_socket in sockets:
                    try:
                        upstream_socket.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        # The relay may have closed this socket concurrently.
                        continue
                return

    def _open(self, method: str, path: str, headers: list[tuple[str, str]], body: bytes):
        connection, prefix = _connection(self._bridge_server.config.upstream, self._bridge_server.config.upstream_timeout)
        done = threading.Event()
        cancelled = threading.Event()
        sockets = []
        watcher = threading.Thread(target=self._watch_disconnect, args=(sockets, done, cancelled), daemon=True)
        watcher.start()
        try:
            connection.connect()
            sockets.append(connection.sock)
            if cancelled.is_set():
                raise ConnectionAbortedError("downstream disconnected")
            connection.putrequest(method, prefix + path, skip_accept_encoding=True)
            for key, value in _headers(headers):
                connection.putheader(key, value)
            connection.putheader("Content-Length", str(len(body)))
            connection.putheader("Connection", "close")
            connection.endheaders(body)
            response = connection.getresponse()
            return connection, response, done, watcher
        except BaseException:
            done.set()
            connection.close()
            watcher.join(timeout=1)
            raise

    def _relay(self, response: http.client.HTTPResponse) -> None:
        self.send_response_only(response.status, response.reason)
        headers = response.getheaders()
        connection_tokens = {token.strip().lower() for key, value in headers
                             if key.lower() == "connection" for token in value.split(",")}
        forbidden = HOP_HEADERS | connection_tokens | {MISS_HEADER.lower()}
        for key, value in headers:
            if key.lower() not in forbidden:
                self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self._response_started = True
        self.close_connection = True
        while True:
            chunk = response.read1(65536)
            if not chunk:
                break
            self.wfile.write(chunk)
            self.wfile.flush()

    def _remote(self, body: bytes, auth: str) -> int:
        self._bridge_server.metrics.add(wire_bytes=len(body))
        if self.path != PROTOCOL_PATH or self.command != "POST":
            self._json(404, {"error": "bridge protocol endpoint required"})
            return 404
        # The namespace is derived here, never accepted from the peer.
        namespace = _namespace(auth, self._bridge_server.config.upstream, "", "")
        try:
            request = decode_request(body, self._bridge_server.cache, namespace, self._bridge_server.config.max_body_bytes)
        except CacheMiss as miss:
            self._json(409, {"error": "cache_miss", "missing": miss.missing}, cache_miss=True)
            return 409
        inner_auth = [value for key, value in request.headers if key.lower() == "authorization"]
        if inner_auth != [auth]:
            raise ValueError("authorization envelope mismatch")
        self._bridge_server.metrics.add(plain_bytes=len(request.body),
                                chunk_hits=request.chunk_hits, chunk_count=request.chunk_count,
                                upstream_dispatches=1)
        opened = self._open(request.method, request.path, request.headers, request.body)
        return self._finish_relay(opened)

    def _finish_relay(self, opened) -> int:
        connection, response, done, watcher = opened
        try:
            status = response.status
            self._relay(response)
            return status
        finally:
            done.set()
            response.close()
            connection.close()
            # The daemon exits on its next poll; do not hold downstream EOF for it.
            watcher.join(timeout=0)

    def _local(self, body: bytes, auth: str) -> int:
        headers = list(self.headers.items())
        namespace = _namespace(auth, self._bridge_server.config.upstream, "", "")
        max_body_bytes = self._bridge_server.config.max_body_bytes
        encoded = encode_request(self.command, self.path, headers, body, self._bridge_server.cache,
                                 namespace, max_body_bytes=max_body_bytes)
        outer_headers = [("Authorization", auth), ("Content-Type", "application/json"),
                         ("Content-Encoding", "gzip")]
        opened = self._open("POST", PROTOCOL_PATH, outer_headers, encoded.data)
        wire_bytes = len(encoded.data)
        connection, response, done, watcher = opened
        if response.status == 409 and response.getheader(MISS_HEADER) == "1":
            # This response is emitted only before remote inference dispatch.
            response.read(1024 * 1024)
            done.set()
            response.close()
            connection.close()
            watcher.join(timeout=1)
            self._bridge_server.metrics.add(cache_miss_retries=1)
            encoded_full = encode_request(self.command, self.path, headers, body,
                                          self._bridge_server.cache, namespace, full=True,
                                          max_body_bytes=max_body_bytes)
            wire_bytes += len(encoded_full.data)
            opened = self._open("POST", PROTOCOL_PATH, outer_headers, encoded_full.data)
        self._bridge_server.cache.put_many(namespace, encoded.chunks)
        self._bridge_server.metrics.add(plain_bytes=len(body), wire_bytes=wire_bytes,
                                chunk_hits=encoded.chunk_hits, chunk_count=encoded.chunk_count)
        return self._finish_relay(opened)

    def _handle(self) -> None:
        self._response_started = False
        self.close_connection = True
        started = time.monotonic()
        status = 500
        try:
            if self.path == "/health" and self.command == "GET":
                self._json(200, {"ok": True, "mode": self._bridge_server.config.mode, "protocol": 1})
                status = 200
                return
            auth = self.headers.get("Authorization", "")
            expected = "Bearer " + self._bridge_server.config.api_key
            if not hmac.compare_digest(auth.encode(), expected.encode()):
                self._json(401, {"error": "unauthorized"})
                status = 401
                return
            if self.path == "/metrics" and self.command == "GET":
                self._json(200, self._bridge_server.metrics.snapshot())
                status = 200
                return
            body = self._read_body()
            action = {"local": self._local, "remote": self._remote}[self._bridge_server.config.mode]
            status = action(body, auth)
        except (ValueError, TypeError, KeyError, OverflowError, gzip.BadGzipFile, EOFError, zlib.error):
            status = 400
            if not self._response_started:
                self._json(400, {"error": "invalid bridge request"})
        except (OSError, http.client.HTTPException):
            status = 502
            if not self._response_started:
                try:
                    self._json(502, {"error": "upstream connection failed; request was not replayed"})
                except OSError:
                    pass
        finally:
            self._bridge_server.metrics.add(requests=1, elapsed_seconds=time.monotonic() - started,
                                    **{f"status_{status}": 1})

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_PATCH = _handle
    do_DELETE = _handle
    do_OPTIONS = _handle
    do_HEAD = _handle


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("local", "remote"))
    parser.add_argument("--listen", required=True, metavar="127.0.0.1:PORT")
    parser.add_argument("--upstream", required=True, help="loopback http URL, without /v1 suffix")
    parser.add_argument("--api-key-file", required=True, type=Path)
    parser.add_argument("--cache-mib", type=int, default=256)
    parser.add_argument("--cache-ttl", type=float, default=900)
    parser.add_argument("--max-body-mib", type=int, default=128)
    parser.add_argument("--upstream-timeout", type=float, default=3600)
    args = parser.parse_args()
    try:
        host, port = args.listen.rsplit(":", 1)
        key = args.api_key_file.read_text(encoding="utf-8-sig").strip()
        config = BridgeConfig(args.mode, args.upstream, key, args.max_body_mib * 1024 * 1024,
                              args.cache_mib * 1024 * 1024, args.cache_ttl, args.upstream_timeout)
        if min(config.max_body_bytes, config.cache_bytes, config.cache_ttl, config.upstream_timeout) <= 0:
            raise ValueError("limits must be positive")
        server = BridgeServer((host, int(port)), config)
    except (OSError, ValueError):
        parser.error("invalid listener, upstream, limits, or unreadable/empty API key file")
    print(f"Hermes inference bridge ready: mode={args.mode} listen={host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
