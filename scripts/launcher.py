#!/usr/bin/env python3
"""Local web interface for one headless match at a time."""
import argparse
from collections import deque
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
import ipaddress
import json
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent.parent
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--port', type=int, default=8765)
parser.add_argument('--listen', default='127.0.0.1', help='specific IPv4 address to listen on')
parser.add_argument('--token-file', type=Path, help='file containing a long random access key')
parser.add_argument('--root', default=str(Path.home() / 'TotalAnnihilation'))
parser.add_argument('--map-tool', type=Path, default=Path.home() / '.local/bin/nanolathe-llm-arena-maps')
parser.add_argument('--output-dir', default=str(Path.home() / 'ta-llm-experiments'))
parser.add_argument('--ssh-target', default='')
parser.add_argument('--ssh-key', default='')
parser.add_argument('--dsh-path', default='dsh')
parser.add_argument('--provider', default='')
parser.add_argument('--model', default='')
parser.add_argument('--mcp-python', default=str(Path.home() / 'ta-headless-mcp/.venv/bin/python'))
parser.add_argument('--remote-python', default='/home/denis/ta-commander/.venv/bin/python')
parser.add_argument('--remote-commander', default='/home/denis/ta-commander/dsh_commander.py')
parser.add_argument('--remote-runner', default='/home/denis/ta-commander/remote_commander.py')
parser.add_argument('--remote-output', default='/home/denis/ta-commander/ui-runs')
args = parser.parse_args()
try:
    listen_ip = ipaddress.IPv4Address(args.listen)
except ipaddress.AddressValueError:
    parser.error('--listen must be a specific IPv4 address')
if listen_ip.is_unspecified or listen_ip.is_multicast:
    parser.error('--listen must be a specific unicast IPv4 address')
if not listen_ip.is_loopback and args.token_file is None:
    parser.error('--token-file is required when listening on the network')
access_key = None
if args.token_file is not None:
    token_file = args.token_file.expanduser()
    if token_file.stat().st_mode & 0o077:
        parser.error('token file must not be accessible to group or others (chmod 600)')
    access_key = token_file.read_text(encoding='utf-8').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', access_key):
        parser.error('token file must contain a random 32–128 character URL-safe key')
sessions = set()
login_attempts = {}
output_dir = Path(args.output_dir).expanduser().resolve()
output_dir.mkdir(parents=True, exist_ok=True)
defaults = {k: getattr(args, k) for k in ('root','ssh_target','ssh_key','dsh_path','provider','model')}
defaults.update({'map':'The Pass','seed':1234,'ticks':18000,'interval':900,'trace_every':300,
                 'level':'hard','opponent':'retail','opponent_persona':'hard','controller':'mcp'})
lock = threading.Lock()
state = {'status':'idle','lines':deque(maxlen=400),'exit_code':None,'files':{},'pid':None,'stop_requested':False}
process = None
control_directory = None
preview_cache = {}
live_frames = deque(maxlen=2000)
live_generation = 0


def run_job(cmd):
    global process, control_directory
    found = {}
    journal = None
    try:
        for line in process.stdout:
            if line.startswith('TA_FRAME '):
                try:
                    frame = json.loads(line[len('TA_FRAME '):])
                    if not isinstance(frame, dict) or not isinstance(frame.get('frame'), dict):
                        raise ValueError('invalid frame')
                    with lock:
                        sequence = live_frames[-1]['seq'] + 1 if live_frames else 1
                        live_frames.append({'seq': sequence, 'received': time.time(), 'data': frame})
                except (ValueError, json.JSONDecodeError):
                    with lock: state['lines'].append('Некорректный снимок карты от арены')
                continue
            with lock:
                state['lines'].append(line.rstrip())
            match = re.search(r'Experiment log: (\S+) VM report: (\S+) VM trace: (\S+)', line)
            if match:
                found = dict(zip(('log','report','trace'), map(Path, match.groups())))
            match = re.match(r'Match journal: ([^;\s]+)', line)
            if match:
                candidate = Path(match.group(1)).resolve()
                if candidate.parent == output_dir and re.fullmatch(r'match-[A-Za-z0-9-]+\.jsonl', candidate.name):
                    journal = candidate
        code = process.wait()
        if journal is not None and journal.is_file():
            suffix = journal.name.removeprefix('match-').removesuffix('.jsonl')
            target = output_dir / ('view-log-' + suffix + '.html')
            result = subprocess.run([sys.executable, str(BASE/'scripts/decision_report.py'), str(journal),
                                     '--output', str(target)], capture_output=True, text=True)
            if result.returncode == 0:
                with lock: state['files']['log_html'] = target.name
            else:
                with lock: state['lines'].append('Ошибка подготовки журнала: ' + result.stderr[:1000])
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
            if control_directory is not None:
                shutil.rmtree(control_directory, ignore_errors=True)
                control_directory = None
            state['exit_code'] = code
            state['status'] = 'stopped' if state.get('stop_requested') else 'completed' if code == 0 else 'failed'
    except Exception as exc:
        with lock:
            if control_directory is not None:
                shutil.rmtree(control_directory, ignore_errors=True)
                control_directory = None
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
    unlimited = data.get('unlimited', False)
    if not isinstance(unlimited, bool): raise ValueError('Некорректное поле: unlimited')
    controller = data.get('controller', 'mcp')
    if controller not in ('mcp', 'simple'): raise ValueError('Некорректный режим управления')
    cmd = [sys.executable, str(BASE/'scripts'/('mcp_launcher.py' if controller == 'mcp' else 'run.py')), '--live', '--output-dir', str(output_dir)]
    if controller == 'mcp':
        for key in ('mcp_python', 'remote_python', 'remote_commander', 'remote_runner', 'remote_output'):
            cmd.extend(['--' + key.replace('_', '-'), getattr(args, key)])
    if unlimited: cmd.append('--unlimited')
    for k,v in values.items():
        if v != '': cmd.extend(['--'+k.replace('_','-'), str(v)])
    return cmd


def control_request(payload):
    with lock:
        directory = control_directory
        active = state['status'] == 'running'
    if not directory or not active:
        raise ValueError('Управление доступно только во время партии DSH + MCP')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(4)
        connection.connect(str(Path(directory) / 'control.sock'))
        connection.sendall((json.dumps(payload, ensure_ascii=False) + '\n').encode())
        with connection.makefile('rb') as stream:
            line = stream.readline(2_000_001)
    if not line.endswith(b'\n') or len(line) > 2_000_000:
        raise ValueError('Некорректный ответ игрового моста')
    response = json.loads(line)
    if not response.get('ok'):
        raise ValueError(response.get('error', 'Ошибка игрового моста'))
    return response['result']


class Handler(BaseHTTPRequestHandler):
    def respond(self, code, payload, content_type='application/json; charset=utf-8', headers=None):
        if isinstance(payload, (dict,list)): payload = json.dumps(payload,ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(payload)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        for key, value in (headers or {}).items(): self.send_header(key, value)
        self.end_headers(); self.wfile.write(payload)
    def valid_host(self):
        allowed = {f'{args.listen}:{args.port}'}
        if listen_ip.is_loopback: allowed.add(f'localhost:{args.port}')
        return self.headers.get('Host','') in allowed
    def authenticated(self):
        if access_key is None: return True
        cookie = SimpleCookie()
        try: cookie.load(self.headers.get('Cookie',''))
        except Exception: return False
        value = cookie.get('ta_session')
        with lock: return bool(value and value.value in sessions)
    def do_GET(self):
        if not self.valid_host(): return self.respond(403,{'error':'Forbidden'})
        path = urlparse(self.path).path
        if path == '/': return self.respond(200,(BASE/'ui/index.html').read_bytes(),'text/html; charset=utf-8')
        if not self.authenticated(): return self.respond(401,{'error':'Требуется ключ доступа'})
        if path in ('/api/maps', '/api/map-preview'):
            query = parse_qs(urlparse(self.path).query)
            root = query.get('root', [args.root])[0]
            name = query.get('map', [''])[0]
            if not root or len(root) > 500 or '\x00' in root or len(name) > 300 or '\x00' in name:
                return self.respond(400,{'error':'Некорректный путь к игре или название карты'})
            if path == '/api/map-preview' and not name:
                return self.respond(400,{'error':'Не указана карта'})
            cache_key = (root, name)
            if name:
                with lock: cached = preview_cache.get(cache_key)
                if cached is not None: return self.respond(200,cached,'image/png')
            cmd = [str(args.map_tool.expanduser()), '-root', str(Path(root).expanduser())]
            if name: cmd += ['-map', name]
            try:
                result = subprocess.run(cmd, capture_output=True, timeout=30)
                if result.returncode:
                    return self.respond(422,{'error':result.stderr.decode('utf-8','replace')[:500] or 'Не удалось прочитать карту'})
                if name:
                    if not result.stdout.startswith(b'\x89PNG\r\n\x1a\n'):
                        return self.respond(500,{'error':'Некорректная миниатюра'})
                    with lock:
                        if len(preview_cache) >= 100: preview_cache.clear()
                        preview_cache[cache_key] = result.stdout
                    return self.respond(200,result.stdout,'image/png')
                maps = json.loads(result.stdout)
                return self.respond(200,{'maps':maps})
            except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                return self.respond(500,{'error':f'Не удалось загрузить каталог карт: {exc}'})
        if path == '/api/state':
            with lock: snapshot = {**state,'lines':list(state['lines']),'files':dict(state['files']),
                                   'live_generation':live_generation}
            snapshot['defaults'] = defaults
            return self.respond(200,snapshot)
        if path == '/api/control':
            try: return self.respond(200, control_request({'operation':'status'}))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                return self.respond(409, {'error': str(exc)})
        if path == '/api/journals':
            paths = [p for p in output_dir.glob('view-log-*.html')
                     if p.is_file() and re.fullmatch(r'view-log-[A-Za-z0-9-]+\.html', p.name)]
            paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return self.respond(200, {'journals': [p.name for p in paths[:50]]})
        if path == '/api/live':
            query = parse_qs(urlparse(self.path).query)
            try:
                after = max(0, int(query.get('after', ['0'])[0]))
                generation = int(query.get('generation', ['0'])[0])
            except ValueError:
                return self.respond(400,{'error':'Некорректный номер снимка'})
            with lock:
                current = live_generation
                if generation != current: after = 0
                frames = [f for f in live_frames if f['seq'] > after][:200]
                latest = live_frames[-1]['seq'] if live_frames else 0
                battle = state.get('battle')
            return self.respond(200,{'generation':current,'frames':frames,'latest':latest,'battle':battle})
        if path.startswith('/files/'):
            name = path.removeprefix('/files/')
            if not re.fullmatch(r'view-(?:map|report|log)-[A-Za-z0-9-]+\.html',name): return self.respond(404,{'error':'Not found'})
            target = output_dir/name
            if target.is_file(): return self.respond(200,target.read_bytes(),'text/html; charset=utf-8')
        return self.respond(404,{'error':'Not found'})
    def do_POST(self):
        global process, live_generation, control_directory
        if not self.valid_host() or self.headers.get('Origin') != 'http://' + self.headers.get('Host',''):
            return self.respond(403,{'error':'Forbidden'})
        if self.path not in ('/api/login','/api/start','/api/stop','/api/instruction','/api/orders'): return self.respond(404,{'error':'Not found'})
        try:
            length = int(self.headers.get('Content-Length','0'))
            if length <= 0 or length > 16384: raise ValueError('Некорректный размер запроса')
            data = json.loads(self.rfile.read(length))
            if not isinstance(data,dict): raise ValueError('Некорректные данные')
            if self.path == '/api/login':
                supplied = data.get('key', '')
                if not isinstance(supplied, str) or len(supplied) > 128: raise ValueError('Некорректный ключ')
                with lock:
                    now = time.monotonic()
                    attempts = login_attempts.setdefault(self.client_address[0], deque())
                    while attempts and attempts[0] < now - 60: attempts.popleft()
                    if len(attempts) >= 5: return self.respond(429,{'error':'Слишком много попыток. Подождите минуту.'})
                    attempts.append(now)
                    if access_key is None or not hmac.compare_digest(supplied, access_key):
                        return self.respond(401,{'error':'Неверный ключ доступа'})
                    attempts.clear()
                    session = secrets.token_urlsafe(32)
                    sessions.add(session)
                return self.respond(200,{'ok':True},headers={'Set-Cookie': f'ta_session={session}; HttpOnly; SameSite=Strict; Path=/'})
            if not self.authenticated(): return self.respond(401,{'error':'Требуется ключ доступа'})
            if self.path == '/api/instruction':
                return self.respond(200, control_request({'operation':'instruction', 'text':data.get('text')}))
            if self.path == '/api/orders':
                return self.respond(200, control_request({'operation':'orders', 'match_id':data.get('match_id'),
                    'turn_id':data.get('turn_id'), 'observation_id':data.get('observation_id'), 'commands':data.get('commands')}))
            if self.path == '/api/stop':
                with lock:
                    if state['status'] != 'running' or process is None or process.poll() is not None:
                        return self.respond(409, {'error':'Нет активной партии'})
                    state['stop_requested'] = True
                    state['status'] = 'stopping'
                    state['lines'].append('Остановка партии по запросу пользователя.')
                    process.terminate()
                return self.respond(200, {'ok':True})
            cmd = build_command(data)
            with lock:
                if state['status'] in ('running','stopping'): return self.respond(409,{'error':'Партия уже запущена'})
                if data.get('controller', 'mcp') == 'mcp':
                    control_directory = tempfile.mkdtemp(prefix='ta-control-')
                    cmd.extend(['--control-socket', str(Path(control_directory) / 'control.sock')])
                try:
                    process = subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
                except OSError:
                    if control_directory is not None:
                        shutil.rmtree(control_directory, ignore_errors=True)
                        control_directory = None
                    raise
                live_generation += 1
                live_frames.clear()
                state.update(status='running',lines=deque(maxlen=400),exit_code=None,files={},pid=process.pid,stop_requested=False,
                             battle={'map':data['map'],'root':data['root'],'trace_every':data['trace_every']})
                threading.Thread(target=run_job,args=(cmd,),daemon=True).start()
            self.respond(200,{'ok':True})
        except (ValueError,TypeError,json.JSONDecodeError,OSError) as exc:
            self.respond(400,{'error':str(exc)})

print(f'Откройте http://{args.listen}:{args.port}',flush=True)
ThreadingHTTPServer((str(listen_ip),args.port),Handler).serve_forever()
