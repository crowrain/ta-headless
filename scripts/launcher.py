#!/usr/bin/env python3
"""Local web interface for one headless match at a time."""
import argparse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent.parent
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--port', type=int, default=8765)
parser.add_argument('--root', default=str(Path.home() / 'TotalAnnihilation'))
parser.add_argument('--output-dir', default=str(Path.home() / 'ta-llm-experiments'))
parser.add_argument('--ssh-target', default='')
parser.add_argument('--ssh-key', default='')
parser.add_argument('--dsh-path', default='dsh')
parser.add_argument('--provider', default='')
parser.add_argument('--model', default='')
args = parser.parse_args()
output_dir = Path(args.output_dir).expanduser().resolve()
output_dir.mkdir(parents=True, exist_ok=True)
defaults = {k: getattr(args, k) for k in ('root','ssh_target','ssh_key','dsh_path','provider','model')}
defaults.update({'map':'The Pass','seed':1234,'ticks':18000,'interval':900,'trace_every':300,
                 'level':'hard','opponent':'retail','opponent_persona':'hard'})
lock = threading.Lock()
state = {'status':'idle','lines':deque(maxlen=400),'exit_code':None,'files':{},'pid':None}
process = None


def run_job(cmd):
    global process
    found = {}
    try:
        for line in process.stdout:
            with lock:
                state['lines'].append(line.rstrip())
            match = re.search(r'Experiment log: (\S+) VM report: (\S+) VM trace: (\S+)', line)
            if match:
                found = dict(zip(('log','report','trace'), map(Path, match.groups())))
        code = process.wait()
        if code == 0 and all(p.exists() for p in found.values()) and len(found) == 3:
            suffix = found['report'].name.removeprefix('report-').removesuffix('.json')
            for key, script, command in [
                ('report_html', 'report.py', [str(found['report']), '--trace', str(found['trace'])]),
                ('map_html', 'map_report.py', [str(found['trace']), '--log', str(found['log'])])]:
                target = output_dir / (('view-report-' if key == 'report_html' else 'view-map-') + suffix + '.html')
                result = subprocess.run([sys.executable, str(BASE/'scripts'/script), *command, '--output', str(target)], capture_output=True, text=True)
                if result.returncode == 0:
                    with lock: state['files'][key] = target.name
                else:
                    with lock: state['lines'].append(f'Ошибка подготовки {key}: {result.stderr[:1000]}')
        with lock:
            state['exit_code'] = code
            state['status'] = 'completed' if code == 0 else 'failed'
    except Exception as exc:
        with lock:
            state['status'] = 'failed'
            state['lines'].append('Ошибка: ' + str(exc))


def text_field(data, key, required=True, max_len=500):
    value = data.get(key, '')
    if not isinstance(value, str) or len(value) > max_len or '\x00' in value or (required and not value.strip()):
        raise ValueError(f'Некорректное поле: {key}')
    return value.strip()


def build_command(data):
    values = {k:text_field(data,k,k != 'ssh_key') for k in ('root','ssh_target','ssh_key','dsh_path','provider','model','map')}
    for key in ('seed','ticks','interval','trace_every'):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < (0 if key == 'seed' else 1) or value > 10000000:
            raise ValueError(f'Некорректное число: {key}')
        values[key] = value
    for key, choices in {'level':('easy','medium','hard'), 'opponent':('retail','scripted','utility','tactics','util+tac'), 'opponent_persona':('easy','medium','hard','max')}.items():
        if data.get(key) not in choices: raise ValueError(f'Некорректное поле: {key}')
        values[key] = data[key]
    cmd = [sys.executable, str(BASE/'scripts/run.py'), '--output-dir', str(output_dir)]
    for k,v in values.items():
        if v != '': cmd.extend(['--'+k.replace('_','-'), str(v)])
    return cmd


class Handler(BaseHTTPRequestHandler):
    def respond(self, code, payload, content_type='application/json; charset=utf-8'):
        if isinstance(payload, (dict,list)): payload = json.dumps(payload,ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(payload)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.end_headers(); self.wfile.write(payload)
    def valid_host(self):
        return self.headers.get('Host','') in (f'127.0.0.1:{args.port}',f'localhost:{args.port}')
    def do_GET(self):
        if not self.valid_host(): return self.respond(403,{'error':'Forbidden'})
        path = urlparse(self.path).path
        if path == '/': return self.respond(200,(BASE/'ui/index.html').read_bytes(),'text/html; charset=utf-8')
        if path == '/api/state':
            with lock: snapshot = {**state,'lines':list(state['lines']),'files':dict(state['files'])}
            snapshot['defaults'] = defaults
            return self.respond(200,snapshot)
        if path.startswith('/files/'):
            name = path.removeprefix('/files/')
            if not re.fullmatch(r'view-(?:map|report)-[A-Za-z0-9-]+\.html',name): return self.respond(404,{'error':'Not found'})
            target = output_dir/name
            if target.is_file(): return self.respond(200,target.read_bytes(),'text/html; charset=utf-8')
        return self.respond(404,{'error':'Not found'})
    def do_POST(self):
        global process
        if not self.valid_host() or self.headers.get('Origin') not in (f'http://127.0.0.1:{args.port}',f'http://localhost:{args.port}'):
            return self.respond(403,{'error':'Forbidden'})
        if self.path != '/api/start': return self.respond(404,{'error':'Not found'})
        try:
            length = int(self.headers.get('Content-Length','0'))
            if length <= 0 or length > 16384: raise ValueError('Некорректный размер запроса')
            data = json.loads(self.rfile.read(length))
            if not isinstance(data,dict): raise ValueError('Некорректные данные')
            cmd = build_command(data)
            with lock:
                if state['status'] == 'running': return self.respond(409,{'error':'Партия уже запущена'})
                process = subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
                state.update(status='running',lines=deque(maxlen=400),exit_code=None,files={},pid=process.pid)
                threading.Thread(target=run_job,args=(cmd,),daemon=True).start()
            self.respond(200,{'ok':True})
        except (ValueError,TypeError,json.JSONDecodeError,OSError) as exc:
            self.respond(400,{'error':str(exc)})

print(f'Откройте http://127.0.0.1:{args.port} (сервер доступен только на этой машине)',flush=True)
ThreadingHTTPServer(('127.0.0.1',args.port),Handler).serve_forever()
