"""Byte-preserving compressed transport and safe replay boundary for remote inference."""
from __future__ import annotations

import gzip
import http.client
import io
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scripts.remote_inference_bridge import (
    BridgeConfig, BridgeHandler, BridgeServer, CacheMiss, ChunkCache, decode_request, encode_request, main,
)


AUTH = [("Authorization", "Bearer test-only-key"), ("Content-Type", "application/json")]


def payload():
    return json.dumps({
        "model": "test-model", "stream": True, "temperature": 0.0,
        "messages": [
            {"role": "system", "content": "prefix " * 12000},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_001", "type": "function", "function": {
                    "name": "capture", "arguments": '{"window": 7}'}}]},
            {"role": "tool", "tool_call_id": "call_001", "content": [
                {"type": "text", "text": "small text: Привет"},
                {"type": "image_url", "image_url": {
                    "url": "data:image/png;base64,aGVsbG8=", "detail": "high"}}]},
        ], "tools": [{"type": "function", "function": {"name": "capture"}}],
        "extra_field": {"precise": 1.23456789012345, "nullable": None},
    }, ensure_ascii=False, indent=1).encode()


def test_exact_tool_image_roundtrip_delta_and_cache_loss():
    body = payload()
    local = ChunkCache(2**20, 60)
    remote = ChunkCache(2**20, 60)
    initial = encode_request("POST", "/v1/chat/completions?tag=1", AUTH, body, local, "route")
    decoded = decode_request(initial.data, remote, "route", 2**20)
    assert decoded.body == body
    assert decoded.headers == AUTH
    assert decoded.path == "/v1/chat/completions?tag=1"
    local.put_many("route", initial.chunks)
    followup_body = body[:-2] + b'  \n}'
    followup = encode_request("POST", "/v1/chat/completions", AUTH, followup_body, local, "route")
    assert followup.chunk_hits > 0
    assert len(followup.data) < len(initial.data)
    assert decode_request(followup.data, remote, "route", 2**20).body == followup_body
    remote.clear()
    with pytest.raises(CacheMiss):
        decode_request(followup.data, remote, "route", 2**20)
    complete = encode_request("POST", "/v1/chat/completions", AUTH, followup_body, local, "route", full=True)
    assert decode_request(complete.data, remote, "route", 2**20).body == followup_body


def history_payload():
    messages = [{"role": "system", "content": "prefix"}]
    messages.extend({"role": "user", "content": f"message {i:03d} " * 800} for i in range(24))
    return json.dumps({"messages": messages}).encode()


@pytest.mark.parametrize("body", [
    history_payload(),
    json.dumps({"messages": [
        {"role": "system", "content": "prefix"},
        {"role": "user", "content": "data:image/webp;base64," + "abcdefg" * 25000},
    ]}).encode(),
], ids=["many_messages", "single_attachment"])
def test_shifted_prefix_reuses_unchanged_history(body):
    local = ChunkCache(2**20, 60)
    remote = ChunkCache(2**20, 60)
    initial = encode_request("POST", "/v1/chat/completions", AUTH, body, local, "route")
    assert decode_request(initial.data, remote, "route", 2**20).body == body
    local.put_many("route", initial.chunks)

    shifted = body.replace(b"prefix", b"prefix!")
    delta = encode_request("POST", "/v1/chat/completions", AUTH, shifted, local, "route")
    assert decode_request(delta.data, remote, "route", 2**20).body == shifted
    sent = json.loads(gzip.decompress(delta.data))["chunks"]
    assert sum(len(delta.chunks[digest]) for digest in sent) < len(shifted) // 10


@pytest.mark.parametrize("full", [False, True])
def test_history_at_body_limit_fits_v1_reference_budget(full):
    body = history_payload()
    encoded = encode_request("POST", "/v1/chat/completions", AUTH, body,
                             ChunkCache(2**20, 60), "route", full=full, max_body_bytes=len(body))
    decoded = decode_request(encoded.data, ChunkCache(2**20, 60), "route", len(body))
    assert decoded.body == body


def test_branch_and_authorization_route_isolation():
    cache = ChunkCache(2**20, 60)
    initial = encode_request("POST", "/v1/chat/completions", AUTH, payload(), cache, "owner-a")
    decode_request(initial.data, cache, "owner-a", 2**20)
    delta = encode_request("POST", "/v1/chat/completions", AUTH, payload(), cache, "owner-a")
    with pytest.raises(CacheMiss):
        decode_request(delta.data, cache, "owner-b", 2**20)
    branch = payload().replace(b"call_001", b"call_002")
    branch_request = encode_request("POST", "/v1/chat/completions", AUTH, branch, cache, "owner-a")
    assert decode_request(branch_request.data, cache, "owner-a", 2**20).body == branch


def test_bounded_cache_and_invalid_chunk_never_construct_request():
    cache = ChunkCache(10, 60)
    cache.put_many("a", {"one": b"123456", "two": b"abcdef"})
    assert not cache.contains("a", "one")
    assert cache.contains("a", "two")
    request = encode_request("POST", "/v1/chat/completions", AUTH, b"original", cache, "a")
    envelope = json.loads(gzip.decompress(request.data))
    envelope["chunks"][next(iter(envelope["chunks"]))] = "dGFtcGVyZWQ="
    with pytest.raises(ValueError, match="digest"):
        decode_request(gzip.compress(json.dumps(envelope).encode()), cache, "a", 10000)


@contextmanager
def serving(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        return

    def do_GET(self):
        body = b'{"data":[{"id":"test-model"}]}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.received.append((self.path, body, self.headers.get("Authorization")))
        if self.path == "/drop":
            self.connection.shutdown(2)
            self.connection.close()
            self.close_connection = True
            return
        if self.path == "/error":
            self.send_response(409)
            self.send_header("Content-Length", "5")
            self.end_headers()
            self.wfile.write(b"error")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b'data: {"token":"first"}\n\n')
        self.wfile.flush()
        self.server.first_chunk.set()
        if self.path == "/cancel":
            self.connection.settimeout(5)
            if self.connection.recv(1) == b"":
                self.server.cancelled.set()
            self.close_connection = True
            return
        if not self.server.release.wait(5):
            return
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


@contextmanager
def bridge_chain():
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    upstream.received = []
    upstream.first_chunk = threading.Event()
    upstream.release = threading.Event()
    upstream.cancelled = threading.Event()
    with serving(upstream) as url:
        remote = BridgeServer(("127.0.0.1", 0), BridgeConfig("remote", url, "test-only-key"))
        with serving(remote) as remote_url:
            local = BridgeServer(("127.0.0.1", 0), BridgeConfig("local", remote_url, "test-only-key"))
            with serving(local):
                try:
                    yield upstream, remote, local
                finally:
                    upstream.release.set()


def send(local, path, body=None, method="POST"):
    conn = http.client.HTTPConnection("127.0.0.1", local.server_port, timeout=5)
    conn.request(method, path, body, dict(AUTH))
    return conn, conn.getresponse()


def test_sse_flushes_before_completion_and_cache_miss_dispatches_once():
    with bridge_chain() as (upstream, remote, local):
        body = payload()
        connection, response = send(local, "/v1/chat/completions", body)
        assert response.status == 200
        assert response.readline() == b'data: {"token":"first"}\n'
        assert not upstream.release.is_set()
        upstream.release.set()
        assert b"[DONE]" in response.read()
        connection.close()
        remote.cache.clear()
        connection, response = send(local, "/v1/chat/completions", body)
        assert b"[DONE]" in response.read()
        connection.close()
        assert [entry[1] for entry in upstream.received] == [body, body]
        assert all(entry[2] == "Bearer test-only-key" for entry in upstream.received)
        metrics = local.metrics.snapshot()
        assert metrics["cache_miss_retries"] == 1
        assert metrics["wire_bytes"] < metrics["plain_bytes"]
        assert metrics["chunk_hits"] > 0


def test_upstream_409_is_not_replayed_and_models_pass_through():
    with bridge_chain() as (upstream, _remote, local):
        connection, response = send(local, "/error", b'{"a":1}')
        assert response.status == 409
        assert response.read() == b"error"
        connection.close()
        assert len(upstream.received) == 1
        connection, response = send(local, "/v1/models", method="GET")
        assert response.status == 200
        assert json.loads(response.read())["data"][0]["id"] == "test-model"
        connection.close()


def test_health_metrics_require_expected_auth_and_do_not_include_content():
    with bridge_chain() as (_upstream, _remote, local):
        connection = http.client.HTTPConnection("127.0.0.1", local.server_port, timeout=5)
        connection.request("GET", "/health")
        assert connection.getresponse().status == 200
        connection.close()
        connection = http.client.HTTPConnection("127.0.0.1", local.server_port, timeout=5)
        connection.request("GET", "/metrics")
        response = connection.getresponse()
        assert response.status == 401
        response.read()
        connection.close()
        connection, response = send(local, "/metrics", method="GET")
        body = response.read()
        assert response.status == 200
        assert b"test-only-key" not in body
        assert isinstance(json.loads(body)["requests"], int)
        connection.close()


def test_upstream_disconnect_is_not_replayed():
    with bridge_chain() as (upstream, _remote, local):
        connection, response = send(local, "/drop", b'{"private":"request"}')
        assert response.status == 502
        assert b"not replayed" in response.read()
        connection.close()
        assert len(upstream.received) == 1


def test_client_disconnect_closes_both_relays_without_replay():
    with bridge_chain() as (upstream, _remote, local):
        connection, response = send(local, "/cancel", payload())
        assert response.readline() == b'data: {"token":"first"}\n'
        response.close()
        connection.close()
        assert upstream.cancelled.wait(5), "upstream did not observe cancellation"
        assert len(upstream.received) == 1


def test_client_reset_cancels_waiting_upstream(monkeypatch):
    class ResetPeer:
        def recv(self, *_args):
            raise ConnectionResetError("peer reset")

    class WaitingUpstream:
        def __init__(self):
            self.closed = threading.Event()

        def shutdown(self, _how):
            self.closed.set()

    handler = object.__new__(BridgeHandler)
    handler.connection = ResetPeer()
    upstream = WaitingUpstream()
    done, cancelled = threading.Event(), threading.Event()
    monkeypatch.setattr("scripts.remote_inference_bridge.select.select",
                        lambda *_args: ([handler.connection], [], []))
    handler._watch_disconnect([upstream], done, cancelled)
    assert cancelled.is_set()
    assert upstream.closed.is_set()


def test_completed_response_does_not_wait_for_disconnect_observer():
    done = threading.Event()
    release_observer = threading.Event()
    observer_ready = threading.Event()
    blocking_join_requested = threading.Event()

    def observe_disconnect():
        observer_ready.set()
        done.wait()
        release_observer.wait()

    class DisconnectObserver(threading.Thread):
        def join(self, timeout=None):
            if timeout is None or timeout > 0:
                blocking_join_requested.set()
            return super().join(timeout)

    class Response(io.BytesIO):
        status = 200
        reason = "OK"

        def getheaders(self):
            return [("Content-Type", "text/event-stream")]

    observer = DisconnectObserver(target=observe_disconnect, daemon=True)
    response = Response(b"data: [DONE]\n\n")
    connection = io.BytesIO()
    handler = object.__new__(BridgeHandler)
    handler.request_version = "HTTP/1.1"
    handler.wfile = io.BytesIO()
    observer.start()
    try:
        assert observer_ready.wait(3), "disconnect observer did not start"
        status = handler._finish_relay((connection, response, done, observer))
        assert status == 200
        assert handler.wfile.getvalue().endswith(b"\r\n\r\ndata: [DONE]\n\n")
        assert done.is_set()
        assert response.closed and connection.closed
        assert observer.is_alive(), "fixture must retain the exiting observer"
        assert not blocking_join_requested.is_set(), "completed response waited for disconnect observer"
    finally:
        done.set()
        release_observer.set()
        threading.Thread.join(observer, timeout=3)


def test_cli_accepts_bom_prefixed_key_file(tmp_path, monkeypatch, capsys):
    key_file = tmp_path / "api.key"
    key_file.write_bytes(b"\xef\xbb\xbftest-only-key\r\n")
    observed = {}

    class Listener:
        def __init__(self, address, config):
            observed["address"] = address
            observed["key"] = config.api_key

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            observed["closed"] = True

    monkeypatch.setattr("scripts.remote_inference_bridge.BridgeServer", Listener)
    monkeypatch.setattr("sys.argv", [
        "remote_inference_bridge.py", "local", "--listen", "127.0.0.1:39797",
        "--upstream", "http://127.0.0.1:39803", "--api-key-file", str(key_file),
    ])
    main()
    assert observed == {"address": ("127.0.0.1", 39797), "key": "test-only-key", "closed": True}
    assert "test-only-key" not in capsys.readouterr().out
