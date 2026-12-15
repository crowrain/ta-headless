#!/usr/bin/env python3
"""Create a standalone interactive tactical map from an arena trace and optional agent log."""
import argparse
import html
import json
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('trace', type=Path)
parser.add_argument('--log', type=Path, help='matching run JSONL with agent observations')
parser.add_argument('--output', type=Path, required=True)
args = parser.parse_args()
trace = json.loads(args.trace.read_text(encoding='utf-8'))
if not trace.get('frames') or not trace.get('world_w') or not trace.get('world_h'):
    parser.error('trace must contain map dimensions and at least one frame')
observations = []
if args.log:
    for line in args.log.read_text(encoding='utf-8').splitlines():
        if line.strip():
            record = json.loads(line)
            if 'observation' in record:
                obs = record['observation']
                if obs.get('map_width') != trace['world_w'] or obs.get('map_height') != trace['world_h']:
                    parser.error('observation dimensions do not match trace')
                observations.append({'observation': obs, 'actions': record.get('actions'), 'error': record.get('error', '')})
data = {'map': trace['map'], 'width': trace['world_w'], 'height': trace['world_h'],
        'labels': trace.get('labels') or [], 'spots': trace.get('spots') or [],
        'frames': trace['frames'], 'events': trace.get('log') or [], 'observations': observations}
encoded = json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c')
page = r'''<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Тактическая карта</title><style>
:root{color-scheme:dark;font:16px system-ui}body{max-width:1100px;margin:2rem auto;padding:0 1rem;background:#111a20;color:#e3edf0}h1{margin-bottom:.2em}p{line-height:1.5}.controls{display:flex;align-items:center;gap:.8rem;flex-wrap:wrap;margin:1rem 0}button,select{padding:.5rem;background:#253841;color:white;border:1px solid #76909a;border-radius:4px}input[type=range]{flex:1;min-width:180px}canvas{display:block;width:100%;height:auto;background:#202d30;border:1px solid #78909a}#info{white-space:pre-wrap;overflow-wrap:anywhere;background:#1a2930;padding:1rem;border-radius:5px;font:14px/1.5 ui-monospace,monospace}.legend{display:flex;gap:1em;flex-wrap:wrap}.muted{color:#b4c5c8}a{color:#9edbff}
</style></head><body><h1>Тактическая карта: MAPNAME</h1><p class="muted">Схема координат без рельефа и тумана войны. Это снимки через заданные интервалы, а не видео. Не используйте полный обзор как наблюдение агента при обучении.</p>
<div class="controls"><label>Источник <select id="mode"><option value="world">Полная карта</option><option value="agent">Наблюдения агента</option></select></label><button id="prev">◀</button><button id="play">▶ Воспроизвести</button><button id="next">▶</button><input id="slider" type="range" min="0" value="0"><strong id="time"></strong></div>
<canvas id="map" width="1100" height="500" aria-label="Схематическая карта расположения объектов"></canvas><p class="legend"><span>🔵 игрок 0 / свои</span><span>🔴 игрок 1 / противник</span><span>◇ месторождение металла</span><span>Пунктир: не завершено</span></p><p class="muted">На полной карте буквы обозначают класс: К — командир, С — строитель, Ф — завод, Э — экономика, З — оборона, Н — наземные, В — воздушные, М — морские, ? — прочие. В наблюдениях агента враг может быть неизвестного типа или обнаружен радаром. Снимки не содержат полную область видимости.</p><h2>События и команды</h2><div id="info"></div><p class="muted">Убедитесь, что trace и журнал относятся к одной партии: автоматически сверяются только размеры карты. Журнал может содержать ответы модели и игровые данные.</p>
<script>const d=DATA;const $=id=>document.getElementById(id);const canvas=$('map'),ctx=canvas.getContext('2d');canvas.height=Math.round(40+1060*d.height/d.width);const colors=['#58c8ff','#ff7474','#e9d284','#b7ed9f'];let timer=null;let mode='world';const roles=['К','С','Ф','Э','З','Н','В','М','?'];
function records(){return mode==='world'?d.frames:d.observations}function tick(r){return mode==='world'?r.t:r.observation.tick}function x(v){return 20+v/d.width*(canvas.width-40)}function y(v){return 20+v/d.height*(canvas.height-40)}function label(s){return String(s??'').slice(0,40)}
function dot(px,py,color,txt,unfinished){ctx.beginPath();ctx.setLineDash(unfinished?[4,3]:[]);ctx.fillStyle=color;ctx.strokeStyle=color;ctx.arc(x(px),y(py),8,0,Math.PI*2);if(unfinished)ctx.stroke();else ctx.fill();ctx.setLineDash([]);ctx.fillStyle='#061116';ctx.font='bold 10px sans-serif';ctx.textAlign='center';ctx.textBaseline='middle';ctx.fillText(txt,x(px),y(py));}
function show(){const arr=records();if(!arr.length){$('info').textContent='Нет снимков для выбранного источника.';return}const i=Math.min(Number($('slider').value),arr.length-1),r=arr[i],t=tick(r);$('slider').max=arr.length-1;$('slider').value=i;$('time').textContent='Такт '+t+' · '+Math.floor(t/1800)+':'+String(Math.floor(t/30)%60).padStart(2,'0')+' · '+(i+1)+'/'+arr.length;ctx.clearRect(0,0,canvas.width,canvas.height);ctx.strokeStyle='#405055';ctx.lineWidth=1;for(let j=1;j<10;j++){ctx.beginPath();ctx.moveTo(x(d.width*j/10),y(0));ctx.lineTo(x(d.width*j/10),y(d.height));ctx.stroke()}for(let j=1;j<5;j++){ctx.beginPath();ctx.moveTo(x(0),y(d.height*j/5));ctx.lineTo(x(d.width),y(d.height*j/5));ctx.stroke()}ctx.fillStyle='#e2c76f';ctx.font='18px sans-serif';ctx.textAlign='center';for(const s of d.spots)ctx.fillText('◇',x(s[0]),y(s[1]));let text=[];
if(mode==='world'){for(const u of r.u||[])dot(u[2],u[3],colors[u[0]]||colors[2],roles[u[1]]||'?',!u[5]);const previous=i?arr[i-1].t:-1;const events=d.events.filter(e=>e.t>previous&&e.t<=t);text.push('События с предыдущего снимка:');for(const e of events)text.push('такт '+e.t+' · игрок '+e.p+' · '+(e.k==='done'?'завершено':'потеряно')+' '+e.u+' · ('+e.x+', '+e.z+')'+(e.k==='lost'?' · последний урон: '+(e.by<0?'неизвестно':'игрок '+e.by):''));if(!events.length)text.push('нет');text.push('', 'Всего объектов на снимке: '+(r.u||[]).length, 'Классы и здоровье записаны без идентификаторов и точных типов.');}
else{const o=r.observation;for(const u of o.units||[])dot(u.x,u.z,colors[0],'С',!u.built);for(const u of o.enemies||[])dot(u.x,u.z,colors[1],u.visible?'В':'?',false);text.push('Свои объекты: '+(o.units||[]).length+'; обнаруженные противники: '+(o.enemies||[]).length,'', 'Команды модели после этого наблюдения:',JSON.stringify(r.actions??{},null,2));if(r.error)text.push('Ошибка: '+r.error);text.push('', 'На карте показаны только объекты из наблюдения; границы обзора не записаны.');}$('info').textContent=text.join('\n');}
$('mode').onchange=()=>{mode=$('mode').value;$('slider').value=0;show()};$('slider').oninput=show;$('prev').onclick=()=>{$('slider').value=Math.max(0,+$('slider').value-1);show()};$('next').onclick=()=>{$('slider').value=Math.min(records().length-1,+$('slider').value+1);show()};$('play').onclick=()=>{if(timer){clearInterval(timer);timer=null;$('play').textContent='▶ Воспроизвести';return}timer=setInterval(()=>{if(+$('slider').value>=records().length-1){clearInterval(timer);timer=null;$('play').textContent='▶ Воспроизвести';return}$('next').click()},500);$('play').textContent='⏸ Пауза'};if(!d.observations.length)$('mode').options[1].disabled=true;show();</script></body></html>'''
args.output.parent.mkdir(parents=True, exist_ok=True)
args.output.write_text(page.replace('MAPNAME', html.escape(str(trace['map']))).replace('DATA', encoded), encoding='utf-8')
print(args.output)
