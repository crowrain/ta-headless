#!/usr/bin/env python3
"""Create a standalone battle report from ai-arena report/trace JSON."""
import argparse
from collections import Counter
import html
import json
import re
from pathlib import Path


def esc(value):
    return html.escape(str(value))


def unit_label(value):
    key = str(value)
    if not re.fullmatch(r'[A-Za-z0-9_]{1,32}', key):
        return esc(key)
    key = key.lower()
    guide = 'https://guide.coreprime.net/en/ta/units/' + key + '/'
    image = 'https://guide.coreprime.net/media/ta/units/' + key + '.png'
    return (f'<a class="unit" href="{guide}" target="_blank" rel="noopener noreferrer">'
            f'<img src="{image}" alt="" loading="lazy" referrerpolicy="no-referrer" '
            f'onerror="this.hidden=true"><span>{esc(value)}</span></a>')


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('report', type=Path, help='ai-arena report JSON')
parser.add_argument('--trace', type=Path, help='matching ai-arena trace JSON')
parser.add_argument('--output', type=Path, required=True, help='output HTML file')
args = parser.parse_args()
report = json.loads(args.report.read_text(encoding='utf-8'))
players = report['players']
trace = json.loads(args.trace.read_text(encoding='utf-8')) if args.trace else None
if trace is not None and trace.get('map') != report.get('map'):
    parser.error('trace map does not match report map')

parts = []
parts.append('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
             '<meta name="viewport" content="width=device-width,initial-scale=1">'
             '<title>Отчёт о партии Total Annihilation</title><style>'
             ':root{color-scheme:light dark;font-family:system-ui,sans-serif}'
             'body{max-width:1000px;margin:2rem auto;padding:0 1rem;line-height:1.5}'
             'h1,h2{line-height:1.2}h2{margin-top:2rem}'
             '.muted{opacity:.75}.cards{display:flex;flex-wrap:wrap;gap:.8rem}'
             '.card{border:1px solid #8886;border-radius:.65rem;padding:.7rem 1rem;min-width:9rem}'
             '.value{font-size:1.6rem;font-weight:700}table{border-collapse:collapse;width:100%;margin:1rem 0}'
             'th,td{text-align:left;padding:.45rem;border-bottom:1px solid #8885}'
             'th.num,td.num{text-align:right;font-variant-numeric:tabular-nums}'
             '.barrow{display:grid;grid-template-columns:9rem 1fr 3rem;gap:.6rem;align-items:center;margin:.35rem 0}'
             '.unit{display:inline-flex;align-items:center;gap:.4rem;color:inherit;overflow-wrap:anywhere}'
             '.unit img{width:32px;height:32px;object-fit:contain;image-rendering:pixelated}.unit img[hidden]{display:none}'
             '.track{background:#8883;border-radius:4px;height:1rem}.bar{height:100%;background:#358cbe;border-radius:4px}'
             '@media(max-width:500px){.barrow{grid-template-columns:7rem 1fr 2rem}th,td{padding:.3rem}}'
             '</style></head><body>')
parts.append('<h1>Партия Total Annihilation</h1>')
parts.append(f'<p class="muted">Карта: {esc(report["map"])} · seed: {esc(report["seed"])} · '
             f'{esc(report["ticks"])} тактов · окончание: {esc(report["reason"])}</p>')
parts.append('<p>Созданные объекты включают технику и постройки, строительство которых '
             'было начато. В том числе учитываются объекты, оставшиеся незавершёнными. '
             'Исходные командиры не входят в эти значения.</p>')
parts.append('<p class="muted">Миниатюры и ссылки ведут в справочник '
             '<a href="https://guide.coreprime.net/en/ta/units/" target="_blank" rel="noopener noreferrer">CORE PRIME</a>; '
             'для модифицированных юнитов страница или картинка могут отсутствовать.</p>')
for player in players:
    slot = int(player['slot'])
    built = {str(k): int(v) for k, v in player.get('built', {}).items()}
    parts.append(f'<h2>{esc(player["label"])} · игрок {slot}</h2><div class="cards">')
    for label, value in [('Очки', player['score']), ('Уничтожено всего', player['kills']),
                         ('Потеряно всего', player['losses'])]:
        parts.append(f'<div class="card"><div class="muted">{esc(label)}</div>'
                     f'<div class="value">{esc(value)}</div></div>')
    parts.append('</div><h3>Экономика</h3>')
    resources = player.get('resources')
    if resources:
        parts.append('<p class="muted">За всю партию: поступления в расчёт экономики, '
                     'фактически оплаченный расход, переполнение хранилищ и итоговый запас. '
                     'Поступления могут включать переработку и полученные ресурсы; '
                     'начальный запас в них не входит.</p>')
        parts.append('<table><thead><tr><th>Ресурс</th><th class="num">В начале</th><th class="num">Поступило</th>'
                     '<th class="num">Потрачено</th><th class="num">Переполнение</th>'
                     '<th class="num">В конце</th></tr></thead><tbody>')
        for key, title in [('metal', 'Металл'), ('energy', 'Энергия')]:
            resource = resources[key]
            values = [resource['initial_stock'], resource['produced'], resource['paid'], resource['waste'], resource['final_stock']]
            parts.append(f'<tr><td>{title}</td>' + ''.join(f'<td class="num">{value:,.1f}</td>' for value in values) + '</tr>')
        parts.append('</tbody></table>')
        if any(resources[k].get('direct_credit', 0) or resources[k].get('transfers_out', 0) for k in ('metal', 'energy')):
            parts.append('<p class="muted">Отдельно зафиксированы прямые начисления или передачи ресурсов; '
                         'их значения доступны в JSON-отчёте.</p>')
    else:
        parts.append('<p class="muted">Накопительные показатели ресурсов не записывались в этой партии.</p>')
    parts.append('<h3>Создано по типам</h3>')
    if built:
        maximum = max(built.values()) or 1
        parts.append('<div role="img" aria-label="Количество созданных объектов по типам">')
        for unit, count in sorted(built.items(), key=lambda item: (-item[1], item[0])):
            parts.append(f'<div class="barrow"><span>{unit_label(unit)}</span><div class="track">'
                         f'<div class="bar" style="width:{count * 100 / maximum:.1f}%"></div>'
                         f'</div><strong>{count}</strong></div>')
        parts.append('</div>')
    else:
        parts.append('<p>Созданных объектов нет.</p>')
    if trace is None:
        parts.append('<p class="muted">Разбивка потерь и уничтожений по типам недоступна: '
                     'для этой партии не сохранена запись событий арены.</p>')
        continue
    losses = Counter(str(e['u']) for e in trace.get('log', [])
                     if e.get('k') == 'lost' and e.get('p') == slot)
    credited = Counter(str(e['u']) for e in trace.get('log', [])
                       if e.get('k') == 'lost' and e.get('by') == slot and e.get('p') != slot)
    finished = Counter(str(e['u']) for e in trace.get('log', [])
                       if e.get('k') == 'done' and e.get('p') == slot)
    parts.append('<h3>Завершённые объекты, потери и уничтоженные цели по типам</h3>'
                 '<p class="muted">Только завершённые объекты из записи событий. '
                 'Цель отнесена к игроку по последнему источнику урона; незавершённые '
                 'объекты и события без известного источника в разбивку уничтожений не входят.</p>')
    keys = sorted(set(finished) | set(losses) | set(credited))
    if keys:
        parts.append('<table><thead><tr><th>Тип</th><th class="num">Завершено</th><th class="num">Потеряно</th>'
                     '<th class="num">Уничтожено</th></tr></thead><tbody>')
        for key in keys:
            parts.append(f'<tr><td>{unit_label(key)}</td><td class="num">{finished[key]}</td><td class="num">{losses[key]}</td>'
                         f'<td class="num">{credited[key]}</td></tr>')
        parts.append('</tbody></table>')
    else:
        parts.append('<p>Событий потерь завершённых объектов в записи нет.</p>')
if trace is not None:
    parts.append('<p class="muted">Проверена карта записи; принадлежность trace к конкретному '
                 'запуску (в том числе seed) необходимо подтвердить по имени файла или журналу запуска.</p>')
parts.append('</body></html>')
args.output.parent.mkdir(parents=True, exist_ok=True)
args.output.write_text('\n'.join(parts), encoding='utf-8')
print(args.output)
