#!/usr/bin/env python3
"""Render a readable audit of one match journal without exposing hidden game state."""
import argparse
import html
import json
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('journal', type=Path)
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
labels = {'observation': 'Наблюдение стороны', 'game_event': 'Событие по наблюдениям',
          'submission': 'Предложение агента и проверка моста', 'orders': 'Пакет приказов',
          'orders_sent': 'Приказы отправлены арене', 'memory_update': 'Запись памяти агента — не проверена',
          'agent_summary': 'Вывод агента — не проверен', 'operator_instruction': 'Указание оператора',
          'operator_instruction_delivered': 'Указание доставлено агенту',
          'operator_orders_override': 'Прямой приказ оператора', 'operator_orders_rejected': 'Прямой приказ отклонён',
          'finish': 'Завершение партии'}
parts = ['<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">',
         '<title>Журнал решений</title><style>body{font:15px/1.5 system-ui;max-width:980px;margin:2rem auto;padding:0 1rem}',
         'article{border-top:1px solid #8886;padding:.6rem 0}h2{font-size:1rem}pre{white-space:pre-wrap;overflow-wrap:anywhere}',
         'details{margin:.5rem 0}.note{opacity:.75}</style></head><body><h1>Журнал решений и управления</h1>',
         '<p class="note">Наблюдения относятся к стороне агента. Выводы и память модели не подтверждены автоматически. Результат арены относится ко всему предыдущему пакету.</p>']
with args.journal.open(encoding='utf-8') as file:
    for line in file:
        try: event = json.loads(line)
        except json.JSONDecodeError: continue
        kind = event.get('event')
        if kind == 'tool_call' and event.get('error'):
            title = 'Ошибка вызова инструмента'
        elif kind in labels:
            title = labels[kind]
        else:
            continue
        tick, turn = event.get('tick'), event.get('turn_id')
        if kind == 'game_event':
            value = event.get('data', {})
            tick, turn = value.get('tick'), value.get('turn_id')
        elif kind == 'observation':
            obs = event.get('observation', {})
            value = {key: obs.get(key) for key in ('metal', 'energy', 'enemies', 'last_result', 'last_result_explained')}
            value['own_unit_count'] = len(obs.get('units', []))
        else:
            value = {key: val for key, val in event.items() if key not in ('event', 'match_id', 'observation_id')}
        content = value.get('text') if kind == 'agent_summary' else json.dumps(value, ensure_ascii=False, indent=2)
        meta = f' · ход {turn}' if turn is not None else ''
        meta += f' · такт {tick}' if tick is not None else ''
        parts.append(f'<article><details><summary><strong>{html.escape(title + meta)}</strong></summary><pre>{html.escape(str(content))}</pre></details></article>')
parts.append('</body></html>')
args.output.parent.mkdir(parents=True, exist_ok=True)
args.output.write_text('\n'.join(parts), encoding='utf-8')
