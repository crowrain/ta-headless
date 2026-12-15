#!/usr/bin/env python3
"""Launch one MCP match, reverse tunnel, and remote DSH coordinator."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

parser = argparse.ArgumentParser()
for name in ('root', 'ssh-target', 'dsh-path', 'provider', 'model', 'map', 'level', 'opponent', 'opponent-persona', 'output-dir', 'mcp-python', 'remote-python', 'remote-commander', 'remote-runner', 'remote-output'):
    parser.add_argument('--' + name, required=True)
parser.add_argument('--ssh-key', default='')
for name in ('seed', 'ticks', 'interval', 'trace-every'):
    parser.add_argument('--' + name, required=True, type=int)
parser.add_argument('--unlimited', action='store_true')
parser.add_argument('--live', action='store_true')
parser.add_argument('--control-socket', required=True)
args = parser.parse_args()
if args.ssh_target.startswith('-') or not all(re.fullmatch(r'[A-Za-z0-9._/-]+', x) for x in (args.provider, args.model)):
    parser.error('invalid SSH target, provider or model')
base = Path(__file__).resolve().parent.parent
patch = (base / 'configs/dsh/ta-commander-http.patch.yml').read_text(encoding='utf-8')
patch = patch.replace('provider: basalt-42', 'provider: ' + args.provider).replace('model: Qwen4-35B-A3B-NVFP4-Basalt-Peer', 'model: ' + args.model)
ssh = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8']
if args.ssh_key:
    ssh += ['-i', args.ssh_key, '-o', 'IdentitiesOnly=yes']
processes = []
bridge_lines = []
def forward(proc, capture=False):
    for line in proc.stdout:
        if capture:
            if line.startswith('Match journal: '):
                bridge_lines.append(line.rstrip())
            if line.startswith(('Processing request of type ', 'Created new transport with session ID:',
                                'Terminating session:')):
                continue
        print(line, end='', flush=True)

def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try: proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill(); proc.wait()

def interrupted(signum, frame):
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM, interrupted)
try:
    with tempfile.TemporaryDirectory(prefix='ta-mcp-') as tmp:
        token = secrets.token_urlsafe(48)
        token_path = Path(tmp) / 'token'
        token_path.write_text(token, encoding='ascii'); token_path.chmod(0o600)
        cmd = [args.mcp_python, str(base/'scripts/mcp_match.py'), '--transport', 'streamable-http', '--http-port', '18792', '--token-file', str(token_path), '--turn-timeout', '300']
        cmd += ['--control-socket', args.control_socket]
        cmd += ['--provider', args.provider, '--model', args.model]
        for field in ('root','output_dir','map','seed','ticks','interval','trace_every','level','opponent','opponent_persona'):
            cmd += ['--' + field.replace('_','-'), str(getattr(args, field))]
        if args.unlimited: cmd.append('--unlimited')
        if args.live: cmd.append('--live')
        bridge = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        processes.append(bridge)
        thread = threading.Thread(target=forward, args=(bridge, True), daemon=True); thread.start()
        deadline = time.monotonic() + 20
        while True:
            if bridge.poll() is not None: raise RuntimeError('MCP bridge exited during startup')
            try:
                with socket.create_connection(('127.0.0.1', 18792), timeout=.5): break
            except OSError:
                if time.monotonic() > deadline: raise RuntimeError('MCP bridge startup timed out')
                time.sleep(.2)
        tunnel = subprocess.Popen(ssh + ['-N', '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=15', '-R', '127.0.0.1:18792:127.0.0.1:18792', args.ssh_target], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        processes.append(tunnel)
        threading.Thread(target=forward, args=(tunnel,), daemon=True).start()
        time.sleep(1)
        if tunnel.poll() is not None: raise RuntimeError('SSH reverse tunnel failed')
        config = {'token':token, 'patch':patch, 'run_id':uuid.uuid4().hex, 'run_dir':args.remote_output, 'python':args.remote_python, 'commander':args.remote_commander, 'dsh_path':args.dsh_path, 'profile':'ta-commander'}
        remote_cmd = shlex.join([args.remote_python, args.remote_runner])
        remote = subprocess.Popen(ssh + [args.ssh_target, remote_cmd], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        processes.append(remote)
        threading.Thread(target=forward, args=(remote,), daemon=True).start()
        remote.stdin.write(json.dumps(config) + '\n'); remote.stdin.flush()
        while remote.poll() is None:
            if bridge.poll() is not None: raise RuntimeError('MCP bridge exited during match')
            if tunnel.poll() is not None: raise RuntimeError('SSH reverse tunnel disconnected')
            time.sleep(.5)
        code = remote.returncode
        if code: raise RuntimeError('DSH coordinator exited with status ' + str(code))
        stop(bridge); thread.join(timeout=3)
        for line in bridge_lines:
            match = re.match(r'Match journal: (.+); report: (.+); trace: (.+)$', line)
            if match:
                journal, report, trace = match.groups()
                log = str(Path(journal).with_name(Path(journal).name.replace('match-', 'run-', 1)))
                print(f'Experiment log: {log} VM report: {report} VM trace: {trace}', flush=True)
                break
        sys.exit(0)
except KeyboardInterrupt:
    print('Match stopped by user.', flush=True)
    sys.exit(130)
except (OSError, RuntimeError) as exc:
    print('MCP launcher:', exc, flush=True)
    sys.exit(1)
finally:
    if 'remote' in locals() and remote.stdin:
        try: remote.stdin.close()
        except OSError: pass
        try: remote.wait(timeout=5)
        except subprocess.TimeoutExpired: pass
    for proc in reversed(processes): stop(proc)
