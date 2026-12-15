#!/usr/bin/env python3
"""Run an interactive Nanolathe arena match through DSH over SSH."""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time

from match_service import ArenaProcess, LivePublisher, MatchJournal, MatchManager
from unit_knowledge import enrich_observation

parser = argparse.ArgumentParser()
parser.add_argument('--map', default='Great Divide')
parser.add_argument('--seed', type=int, default=1234)
parser.add_argument('--ticks', type=int, default=2700)
parser.add_argument('--unlimited', action='store_true', help='play without a tick limit')
parser.add_argument('--interval', type=int, default=300)
parser.add_argument('--trace-every', type=int, default=300, help='map snapshot interval in game ticks (30 ticks = 1 second)')
parser.add_argument('--live', action='store_true', help='stream trace frames to stdout')
parser.add_argument('--level', choices=('easy', 'medium', 'hard'), default='hard', help='battle difficulty for retail planner')
parser.add_argument('--opponent', choices=('retail', 'scripted', 'utility', 'tactics', 'util+tac'), default='retail', help='opponent brain')
parser.add_argument('--opponent-persona', choices=('easy', 'medium', 'hard', 'max'), default='hard', help='persona for non-retail opponents; ignored by retail')
parser.add_argument('--root', type=Path, required=True, help='installed Total Annihilation data directory')
parser.add_argument('--arena', type=Path, default=Path.home() / '.local/bin/nanolathe-llm-arena')
parser.add_argument('--output-dir', type=Path, default=Path.home() / 'ta-llm-experiments')
parser.add_argument('--ssh-target', required=True, help='SSH host or user@host for the DSH server')
parser.add_argument('--ssh-key', type=Path, help='optional dedicated SSH private key')
parser.add_argument('--dsh-path', default='dsh', help='DSH executable path on the remote host')
parser.add_argument('--provider', required=True, help='DSH provider ID')
parser.add_argument('--model', required=True, help='model ID configured in DSH')
args = parser.parse_args()
if args.ticks <= 0 or args.interval <= 0 or args.trace_every <= 0 or args.seed < 0:
    parser.error('ticks, interval and trace-every must be positive and seed nonnegative')
if any(not re.fullmatch(r'[A-Za-z0-9._/-]+', value) for value in (args.provider, args.model)):
    parser.error('provider and model must contain only letters, digits, dot, underscore, slash or hyphen')
if args.ssh_target.startswith('-'):
    parser.error('SSH target must not begin with a hyphen')

directory = args.output_dir.expanduser()
directory.mkdir(mode=0o700, parents=True, exist_ok=True)
stamp = time.strftime('%Y%m%d-%H%M%S') + '-' + str(os.getpid())
log_path = directory / ('run-' + stamp + '.jsonl')
report_path = directory / ('report-' + stamp + '.json')
trace_path = directory / ('trace-' + stamp + '.json')
service_log_path = directory / ('match-' + stamp + '.jsonl')
arena = args.arena.expanduser()
root = args.root.expanduser()
game_cmd = [str(arena), 'match', '-root', str(root), '-map', args.map,
            '-seed', str(args.seed), '-raw-seed', '-ticks', str(args.ticks), '-level', args.level,
            '-p', f'llm:medium:0:think={args.interval},react=1', '-p',
            f'{args.opponent}:{args.opponent_persona}:1', '-out', str(report_path),
            '-trace', str(trace_path), '-trace-every', str(args.trace_every)]
if args.unlimited:
    game_cmd.append('-unlimited')
patch_lines = ['- id: agent-default-model', '  config:',
               f'    provider: {args.provider}', f'    model: {args.model}']
remote = ("umask 077; p=$(mktemp /tmp/dsh-ta-profile.XXXXXX.yml); "
          "trap 'rm -f \"$p\"' EXIT; printf '%s\\n' "
          + ' '.join(map(shlex.quote, patch_lines))
          + ' > "$p"; timeout 110 ' + shlex.quote(args.dsh_path)
          + ' --profile headless --patch "$p"')
ssh_cmd = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8']
if args.ssh_key:
    ssh_cmd += ['-i', str(args.ssh_key.expanduser()), '-o', 'IdentitiesOnly=yes']
ssh_cmd += [args.ssh_target, remote]
prompt = '''You are a Total Annihilation AI commander. Return ONLY JSON, without markdown or explanation: {"commands":[...]}. At most 3 commands per observation, at most one command for each actor. Available commands: {"kind":"build","actor":number,"product":"unit key","x":number,"z":number,"spot":number}; {"kind":"produce","actor":number,"product":"unit key","count":number}; {"kind":"move","actor":number,"x":number,"z":number}; {"kind":"attack","actor":number,"target":number}. Use your own completed units only and exact product keys listed in their build_options. For metal extractor use spot index listed in metal_spots; for other buildings use spot -1, near the builder. Priorities: build an extractor, a solar collector, then a vehicle or kbot factory and produce units. After the opening, produce combat units, explore the map, and attack visible enemies. start_positions are public possible starting sites, without owner labels; use scouts to investigate sites other than your own home. Do not interrupt a builder whose order is build or repeat structures already built or under construction. Units and structures under construction are listed in units. An empty commands list is valid while a builder is busy. When giving a build, its x,z must be in map bounds. No tools. Observation follows:\n'''

print('Experiment log:', log_path, 'VM report:', report_path,
      'VM trace:', trace_path, flush=True)
print('Match journal:', service_log_path, flush=True)
def stop_on_sigterm(signum, frame):
    raise KeyboardInterrupt

signal.signal(signal.SIGTERM, stop_on_sigterm)
journal = MatchJournal(service_log_path)
game = None
manager = None
finalized = False
try:
    game = ArenaProcess(game_cmd, live=args.live)
    manager = MatchManager(game, journal)
    publisher = LivePublisher()
    with log_path.open('w', encoding='utf-8') as log:
        for line in game.lines():
            if not line.startswith('TA_OBS '):
                publisher.publish(line)
                continue
            obs = enrich_observation(json.loads(line[len('TA_OBS '):]))
            current = manager.observe(obs)
            if not args.unlimited and obs['tick'] >= args.ticks:
                # The arena stops at this tick, before any new batch can apply.
                sent = manager.submit(manager.match_id, current['turn_id'],
                                      current['observation_id'], {'commands': []})
                log.write(json.dumps({'tick': obs['tick'], 'observation': obs,
                                      'actions': sent['actions'], 'seconds': 0,
                                      'error': '', 'terminal_observation': True,
                                      'match_id': manager.match_id, 'turn_id': current['turn_id'],
                                      'observation_id': current['observation_id']},
                                     ensure_ascii=False) + '\n')
                log.flush()
                continue
            start = time.monotonic()
            error = ''
            raw = ''
            result = {'commands': []}
            try:
                proc = subprocess.run(ssh_cmd, input=prompt + json.dumps(obs, ensure_ascii=False),
                                      text=True, capture_output=True, timeout=130)
                raw = proc.stdout.strip()
                if proc.returncode:
                    error = f'harness exited with status {proc.returncode}: {proc.stderr.strip()[:500]}'
                else:
                    begin = raw.find('{')
                    if begin < 0:
                        raise ValueError('no JSON object in model response')
                    parsed, _ = json.JSONDecoder().raw_decode(raw[begin:])
                    if not isinstance(parsed, dict) or not isinstance(parsed.get('commands'), list):
                        raise ValueError('expected an object with a commands array')
                    result = parsed
            except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
                error = str(exc)
            sent = manager.submit(manager.match_id, current['turn_id'],
                                  current['observation_id'], result, error=error)
            record = {'tick': obs['tick'], 'observation': obs, 'model_response': raw,
                      'actions': sent['actions'], 'seconds': round(time.monotonic() - start, 2),
                      'error': error, 'match_id': manager.match_id, 'turn_id': current['turn_id'],
                      'observation_id': current['observation_id']}
            log.write(json.dumps(record, ensure_ascii=False) + '\n')
            log.flush()
            print('tick', obs['tick'], 'seconds', record['seconds'], 'actions',
                  json.dumps(sent['actions'], ensure_ascii=False), 'error', error, flush=True)
    exit_code = game.process.wait()
    manager.finish('completed' if exit_code == 0 else 'failed', exit_code=exit_code)
    finalized = True
except KeyboardInterrupt:
    if manager and not finalized:
        manager.finish('stopped', error='interrupted')
        finalized = True
    raise
except Exception as exc:
    if manager and not finalized:
        manager.finish('failed', error=str(exc))
        finalized = True
    else:
        journal.write('error', error=str(exc))
    raise
finally:
    if game is not None:
        game.close()
    journal.close()
sys.exit(exit_code)
