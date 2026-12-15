#!/usr/bin/env python3
"""Run paired retail vs util+tac matches and write per-game and summary JSON."""
import argparse
import json
from pathlib import Path
import subprocess
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--root', required=True, type=Path)
parser.add_argument('--arena', type=Path, default=Path.home() / '.local/bin/nanolathe-llm-arena')
parser.add_argument('--output-dir', type=Path, required=True)
parser.add_argument('--maps', nargs='+', default=['The Pass', 'Great Divide', 'Painted Desert'])
parser.add_argument('--seeds', nargs='+', type=int, default=[1, 2, 3])
parser.add_argument('--ticks', type=int, default=54000)
parser.add_argument('--persona', choices=['easy', 'medium', 'hard', 'max'], default='hard')
args = parser.parse_args()
if args.ticks <= 0 or any(s < 0 for s in args.seeds):
    parser.error('ticks must be positive and seeds nonnegative')
out = args.output_dir.expanduser()
out.mkdir(parents=True, exist_ok=True)
results = []
summary_path = out / 'summary.json'
for map_index, name in enumerate(args.maps):
    for seed in args.seeds:
        for modern_slot in (0, 1):
            spec = ['retail:medium:0', f'util+tac:{args.persona}:1'] if modern_slot == 1 else [f'util+tac:{args.persona}:0', 'retail:medium:1']
            stem = f'm{map_index}-seed{seed}-utilslot{modern_slot}'
            path = out / f'{stem}.json'
            if path.exists():
                raise SystemExit(f'refusing to overwrite {path}')
            cmd = [str(args.arena.expanduser()), 'match', '-root', str(args.root.expanduser()), '-map', name,
                   '-seed', str(seed), '-raw-seed', '-ticks', str(args.ticks), '-level', 'hard',
                   '-p', spec[0], '-p', spec[1], '-out', str(path)]
            print('match', name, 'seed', seed, 'util+tac slot', modern_slot, flush=True)
            started = time.monotonic()
            proc = subprocess.run(cmd, text=True, capture_output=True)
            (out / f'{stem}.log').write_text(proc.stdout + proc.stderr, encoding='utf-8')
            if proc.returncode:
                raise SystemExit(f'{stem} failed ({proc.returncode}); see {stem}.log')
            report = json.loads(path.read_text(encoding='utf-8'))
            winner = report['winner']
            result = {'map': name, 'seed': seed, 'util_slot': modern_slot, 'ticks': report['ticks'],
                      'reason': report['reason'], 'winner': 'draw' if winner < 0 else ('util+tac' if winner == modern_slot else 'retail'),
                      'util': {k: report['players'][modern_slot][k] for k in ('score', 'kills', 'losses', 'resources')},
                      'retail': {k: report['players'][1-modern_slot][k] for k in ('score', 'kills', 'losses', 'resources')},
                      'seconds': round(time.monotonic()-started, 2), 'report': path.name}
            results.append(result)
            summary_path.write_text(json.dumps({'settings': {'ticks': args.ticks, 'persona': args.persona, 'level': 'hard',
                                    'raw_seed': True, 'map_list': args.maps, 'seeds': args.seeds},
                                    'results': results}, ensure_ascii=False, indent=2), encoding='utf-8')
            print('result', result['winner'], 'ticks', result['ticks'], 'score', result['util']['score'], result['retail']['score'], flush=True)
print('summary', summary_path)
