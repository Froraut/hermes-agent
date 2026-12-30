"""Restore channels never wait for a shell that has not been spawned yet."""

from __future__ import annotations

import os
import threading

import pytest

from terminal_backends import local_secret_handoff

pytestmark = pytest.mark.platforms("posix")


@pytest.mark.parametrize("size", [0, 64, 4096, 80_000])
def test_restore_pipe_returns_before_reader_and_preserves_bytes(monkeypatch, size):
    payload = b"SYNTH-restore\n" * (size // 14) + b"x" * (size % 14)
    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(local_secret_handoff.os, "pipe", lambda: (read_fd, write_fd))
    returned = threading.Event()
    result = []

    def open_pipe():
        result.append(local_secret_handoff._pipe_with(payload))
        returned.set()

    caller = threading.Thread(target=open_pipe, daemon=True)
    caller.start()
    try:
        assert returned.wait(2), "restore channel waited for its not-yet-spawned reader"
        assert result == [read_fd]
        with os.fdopen(read_fd, "rb", closefd=False) as reader:
            assert reader.read() == payload
    finally:
        os.close(read_fd)
        caller.join(2)


def test_restore_pipe_under_pressure_exits_when_reader_closes(monkeypatch):
    read_fd, write_fd = os.pipe()
    os.set_blocking(write_fd, False)
    try:
        while True:
            os.write(write_fd, b"SYNTH-pressure" * 1024)
    except BlockingIOError:
        pass
    os.set_blocking(write_fd, True)
    monkeypatch.setattr(local_secret_handoff.os, "pipe", lambda: (read_fd, write_fd))
    closed = threading.Event()
    close = os.close

    def close_and_notify(fd):
        close(fd)
        if fd == write_fd:
            closed.set()

    monkeypatch.setattr(local_secret_handoff.os, "close", close_and_notify)
    returned = threading.Event()
    result = []

    def open_pipe():
        result.append(local_secret_handoff._pipe_with(b"SYNTH-declaration\n"))
        returned.set()

    caller = threading.Thread(target=open_pipe, daemon=True)
    caller.start()
    try:
        assert returned.wait(2), "a full pipe blocked creation before the reader could start"
        assert result == [read_fd]
    finally:
        close(read_fd)
        caller.join(2)
    assert closed.wait(2), "restore writer did not close after its reader exited"
