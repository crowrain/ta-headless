#!/usr/bin/env python3
"""Run one remote commander until it exits or its controlling SSH stream closes."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading

config = json.loads(sys.stdin.readline())
run_dir = Path(config['run_dir']).expanduser() / config['run_id']
run_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
with tempfile.TemporaryDirectory(prefix='ta-mcp-', dir=run_dir) as tmp:
    token = Path(tmp) / 'token'
    token.write_text(config['token'], encoding='utf-8')
    token.chmod(0o600)
    patch = Path(tmp) / 'patch.yml'
    patch.write_text(config['patch'], encoding='utf-8')
    patch.chmod(0o600)
    command = [config['python'], config['commander'], '--token-file', str(token),
               '--dsh-path', config['dsh_path'], '--profile', config['profile'],
               '--patch', str(patch), '--state-file', str(run_dir / 'state.json'),
               '--event-log', str(run_dir / 'events.jsonl'), '--timeout', '210']
    proc = subprocess.Popen(command, start_new_session=True)
    def monitor():
        sys.stdin.read()
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    threading.Thread(target=monitor, daemon=True).start()
    print('DSH logs:', run_dir, flush=True)
    try:
        code = proc.wait()
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    sys.exit(code)
