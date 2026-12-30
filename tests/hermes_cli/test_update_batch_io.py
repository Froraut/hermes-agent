"""Large updater Git requests must not deadlock against their own output pipe."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from hermes_cli import update_custody


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("text_mode", [False, True])
def test_large_git_batch_finishes_while_output_is_drained(tmp_path, text_mode, monkeypatch):
    # Keep process-identity probes in the same disposable installation.
    monkeypatch.setattr("hermes_cli._startup_fast.project_root_str", lambda: str(tmp_path))
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    payload = b"payload = '" + b"x" * 8192 + b"'\n"
    oid = subprocess.run(
        ["git", "-C", str(tmp_path), "hash-object", "-w", "--stdin"],
        input=payload, capture_output=True, check=True,
    ).stdout.decode().strip()
    root = Path(update_custody.__file__).resolve().parents[1]
    # The outer deadline also bounds a regression inside communicate(), where
    # the inner timeout was never reached. Its owner watchdog reaps Git.
    script = f'''
import json, sys
sys.path.insert(0, {str(root)!r})
from hermes_cli.update_custody import _run_owner_watched
request = ({oid!r} + "\\n") * 2000
if not {text_mode!r}:
    request = request.encode()
result = _run_owner_watched(
    ["git", "-C", {str(tmp_path)!r}, "cat-file", "--batch"],
    dict(input=request, capture_output=True, text={text_mode!r}, timeout=3),
)
print(json.dumps([result.returncode, len(result.stdout), result.stdout.count({oid!r} if {text_mode!r} else {oid.encode()!r})]))
'''
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=12, check=True)
    code, length, count = json.loads(result.stdout)
    assert code == 0
    assert count == 2000
    assert length == 2000 * (len(f"{oid} blob {len(payload)}\n") + len(payload) + 1)
