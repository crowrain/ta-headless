#!/usr/bin/env python3
"""Run one arena match controlled through MCP over stdio."""
import argparse
from collections import deque
import copy
import hmac
import functools
import json
import logging
import os
import re
import signal
import socketserver
from pathlib import Path
import sys
import threading
import time
import uuid

from match_service import ArenaProcess, MatchJournal, MatchManager, OrderValidator
from match_memory import MatchMemory
from match_events import ObservationEvents
from unit_knowledge import enrich_observation
from match_experience import ExperienceStore, DEFAULT_STORE
from game_knowledge import GameKnowledge


class MatchRuntime:
    def __init__(self, args):
        self.args = args
        self.lock = threading.RLock()
        self.ready = threading.Event()
        self.closed = False
        self.current = None
        self.pending = []
        self.submissions = {}
        self.events = deque(maxlen=1000)
        self.event_detector = ObservationEvents()
        self.results = deque(maxlen=1000)
        self.previous = None
        self.previous_turn = None
        self.previous_actions = []
        self.instructions = []
        self.timeline = deque(maxlen=200)
        self.failure = ''
        output = args.output_dir.expanduser()
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        stamp = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8]
        self.journal = MatchJournal(output / ('match-' + stamp + '.jsonl'))
        self.run_log = (output / ('run-' + stamp + '.jsonl')).open('w', encoding='utf-8')
        report = output / ('report-' + stamp + '.json')
        trace = output / ('trace-' + stamp + '.json')
        cmd = [str(args.arena.expanduser()), 'match', '-root', str(args.root.expanduser()),
               '-map', args.map, '-seed', str(args.seed), '-raw-seed', '-ticks', str(args.ticks),
               '-level', args.level, '-p', f'llm:medium:0:think={args.interval},react=1',
               '-p', f'{args.opponent}:{args.opponent_persona}:1', '-out', str(report),
               '-trace', str(trace), '-trace-every', str(args.trace_every)]
        if args.unlimited:
            cmd.append('-unlimited')
        self.arena = None
        try:
            self.arena = ArenaProcess(cmd, live=args.live)
            self.manager = MatchManager(self.arena, self.journal)
            self.memory = MatchMemory(output / ('memory-' + stamp + '.json'), self.manager.match_id)
            self.experience = ExperienceStore(args.experience_store)
            self.game_knowledge = GameKnowledge(args.game_knowledge)
            self.journal.write('match_start', match_id=self.manager.match_id, map=args.map, seed=args.seed,
                               tick_limit=None if args.unlimited else args.ticks, interval=args.interval,
                               level=args.level, opponent=args.opponent, opponent_persona=args.opponent_persona,
                               provider=args.provider, model=args.model)
        except Exception:
            if self.arena is not None:
                self.arena.close()
            self.run_log.close()
            self.journal.close()
            raise
        print(f'Match journal: {self.journal.file.name}; report: {report}; trace: {trace}', file=sys.stderr, flush=True)
        self.thread = threading.Thread(target=self._run, name='arena-reader', daemon=True)
        self.thread.start()

    def _record_events(self, current):
        obs = current['observation']
        for event in self.event_detector.observe(current, self.previous_turn, self.previous_actions):
            self.events.append(event)
            self.journal.write('game_event', data=event)
        if self.previous is not None and self.previous_turn is not None:
            self.results.append({'turn_id': self.previous_turn, 'observed_at_tick': current['tick'],
                                 'last_result': copy.deepcopy(obs.get('last_result')),
                                 'last_result_explained': copy.deepcopy(obs.get('last_result_explained')),
                                 'source': 'arena_aggregate'})
            result = copy.deepcopy(obs.get('last_result'))
            explanation = copy.deepcopy(obs.get('last_result_explained'))
            self.journal.write('arena_result', match_id=current['match_id'],
                               turn_id=self.previous_turn, observation_id=current['observation_id'],
                               tick=current['tick'], result=result, explanation=explanation)
            self._timeline('arena_result', current, submitted_turn_id=self.previous_turn, result=result,
                           explanation=explanation)
        self._timeline('observation', current, metal=copy.deepcopy(obs.get('metal')),
                       energy=copy.deepcopy(obs.get('energy')), visible_contacts=len([c for c in obs.get('enemies', []) if c.get('visible')]))
        self.previous = copy.deepcopy(obs)

    def _send_locked(self, current, error=''):
        sent = self.manager.submit(current['match_id'], current['turn_id'],
                                   current['observation_id'], {'commands': self.pending}, error=error)
        self.run_log.write(json.dumps({'tick': current['tick'], 'observation': current['observation'],
                                       'actions': sent['actions'], 'error': error,
                                       'match_id': current['match_id'], 'turn_id': current['turn_id'],
                                       'observation_id': current['observation_id'],
                                       'terminal_observation': not self.args.unlimited and current['tick'] >= self.args.ticks},
                                      ensure_ascii=False) + '\n')
        self.run_log.flush()
        self.previous_turn = current['turn_id']
        self.previous_actions = copy.deepcopy(sent['actions']['commands'])
        self._timeline('orders_sent', current, commands=copy.deepcopy(self.previous_actions), error=error)
        self.ready.set()
        return sent

    def _run(self):
        try:
            for line in self.arena.lines():
                if not line.startswith('TA_OBS '):
                    # No arena output is permitted on MCP stdout.
                    print(line, end='', file=sys.stderr, flush=True)
                    continue
                obs = enrich_observation(json.loads(line[len('TA_OBS '):]))
                with self.lock:
                    if self.closed:
                        break
                    self.ready.clear()
                    self.current = self.manager.observe(obs)
                    self.memory.record_observation(obs)
                    self.pending = []
                    self.submissions = {}
                    self._record_events(self.current)
                    if not self.args.unlimited and obs['tick'] >= self.args.ticks:
                        self._send_locked(self.current)
                        continue
                if not self.ready.wait(self.args.turn_timeout):
                    with self.lock:
                        if not self.closed and self.manager.state == 'waiting_for_agent':
                            # A timed-out turn falls back to an empty batch.
                            self.pending = []
                            self._send_locked(self.current, error='turn timeout')
                if self.closed:
                    break
            if not self.closed:
                code = self.arena.process.wait()
                with self.lock:
                    if not self.closed:
                        self.manager.finish('completed' if code == 0 else 'failed', exit_code=code)
        except Exception as exc:
            with self.lock:
                self.failure = str(exc)
                if not self.closed:
                    self.manager.finish('failed', error=self.failure)
            print('Arena error:', exc, file=sys.stderr, flush=True)
        finally:
            if self.arena.process.poll() is None:
                self.arena.process.terminate()
            self.arena.process.wait()

    def _turn(self, match_id, turn_id, observation_id):
        current = self.current
        if (not current or self.manager.state != 'waiting_for_agent' or
                (match_id, turn_id, observation_id) !=
                (current['match_id'], current['turn_id'], current['observation_id'])):
            raise ValueError('match or observation is not the current open turn')
        return current

    def observation(self):
        with self.lock:
            if self.current is None or self.manager.state != 'waiting_for_agent':
                return {'match_id': self.manager.match_id, 'state': self.manager.state,
                        'error': self.failure}
            c = copy.deepcopy(self.current)
            return {**c['observation'], 'match_id': c['match_id'], 'turn_id': c['turn_id'],
                    'observation_id': c['observation_id'], 'state': self.manager.state}

    def read_memory(self):
        with self.lock:
            current = self.current if self.manager.state == 'waiting_for_agent' else None
            return self.memory.read(current)

    def update_memory(self, match_id, turn_id, observation_id, expected_version, changes):
        with self.lock:
            current = self._turn(match_id, turn_id, observation_id)
            result = self.memory.update(expected_version, changes, current['tick'])
            self.journal.write('memory_update', match_id=match_id, turn_id=turn_id,
                               observation_id=observation_id, tick=current['tick'],
                               version=result['version'], changes=changes)
            self._timeline('memory_update', current, version=result['version'], changes=copy.deepcopy(changes))
            return self.memory.read(current)

    def _timeline(self, kind, current=None, **data):
        current = current or {}
        self.timeline.append({'type': kind, 'time': time.time(), 'turn_id': current.get('turn_id'),
                              'tick': current.get('tick'), **data})

    def control_status(self):
        with self.lock:
            current = self.current or {}
            obs = current.get('observation', {})
            unit_fields = ('id', 'generation', 'type', 'name', 'x', 'z', 'hp', 'max_hp', 'built', 'order', 'queue', 'roles')
            return {'match_id': self.manager.match_id, 'state': self.manager.state,
                    'turn_id': current.get('turn_id'), 'observation_id': current.get('observation_id'),
                    'tick': current.get('tick'), 'metal': obs.get('metal'), 'energy': obs.get('energy'),
                    'units': [{k: u[k] for k in unit_fields if k in u} for u in obs.get('units', [])],
                    'contacts': copy.deepcopy(obs.get('enemies', [])),
                    'memory': self.memory.read(current if self.manager.state == 'waiting_for_agent' else None),
                    'experience': self.experience.search(self.args.map, opponent=self.args.opponent, limit=5),
                    'instructions': copy.deepcopy(self.instructions[-30:]),
                    'timeline': copy.deepcopy(list(self.timeline)[-60:]), 'error': self.failure}

    def add_instruction(self, text):
        with self.lock:
            if self.manager.state in ('completed', 'failed', 'stopped') or self.closed:
                raise ValueError('match is not active')
            if not isinstance(text, str) or not text.strip() or len(text) > 2000:
                raise ValueError('instruction must contain 1–2000 characters')
            if sum(item['status'] == 'pending' for item in self.instructions) >= 20:
                raise ValueError('too many pending instructions')
            entry = {'id': uuid.uuid4().hex, 'text': text.strip(), 'status': 'pending',
                     'after_turn': self.manager.turn_id, 'created_at': time.time()}
            self.instructions.append(entry)
            self.journal.write('operator_instruction', match_id=self.manager.match_id, **entry)
            self._timeline('operator_instruction', self.current, instruction=copy.deepcopy(entry))
            return copy.deepcopy(entry)

    def take_instructions(self, match_id, turn_id, observation_id):
        with self.lock:
            current = self._turn(match_id, turn_id, observation_id)
            items = []
            for entry in self.instructions:
                if entry['status'] == 'pending' and entry['after_turn'] < turn_id:
                    entry.update(status='claimed', claimed_turn=turn_id, claimed_at=time.time())
                    self.journal.write('operator_instruction_claimed', match_id=match_id, turn_id=turn_id,
                                       instruction_id=entry['id'])
                if entry.get('claimed_turn') == turn_id:
                    items.append(copy.deepcopy(entry))
            return {'instructions': items}

    def acknowledge_instructions(self, match_id, turn_id, instruction_ids):
        with self.lock:
            if match_id != self.manager.match_id or type(turn_id) is not int or not isinstance(instruction_ids, list):
                raise ValueError('invalid match or instruction ids')
            for entry in self.instructions:
                if entry['id'] in instruction_ids and entry.get('claimed_turn') == turn_id and entry['status'] == 'claimed':
                    entry.update(status='delivered', delivered_turn=turn_id, delivered_at=time.time())
                    self.journal.write('operator_instruction_delivered', match_id=match_id, turn_id=turn_id,
                                       instruction_id=entry['id'], text=entry['text'])
                    self._timeline('instruction_delivered', {'turn_id': turn_id}, instruction_id=entry['id'], text=entry['text'])
            return {'ok': True}

    def agent_summary(self, match_id, turn_id, observation_id, text):
        with self.lock:
            if match_id != self.manager.match_id or type(turn_id) is not int or not 1 <= turn_id <= self.manager.turn_id:
                raise ValueError('invalid match or turn')
            if not isinstance(text, str) or not text.strip() or len(text) > 12000:
                raise ValueError('invalid summary')
            item = {'turn_id': turn_id, 'observation_id': observation_id, 'text': text.strip()}
            self.journal.write('agent_summary', match_id=match_id, **item)
            self._timeline('agent_summary', {'turn_id': turn_id}, text=item['text'])
            return {'recorded': True}

    def manual_orders(self, match_id, turn_id, observation_id, commands):
        with self.lock:
            current = self._turn(match_id, turn_id, observation_id)
            if not isinstance(commands, list) or not 1 <= len(commands) <= 8:
                raise ValueError('commands must contain 1–8 orders')
            normalized, decisions = OrderValidator.validate(current['observation'], {'commands': commands})
            if any(not item['accepted'] for item in decisions):
                self.journal.write('operator_orders_rejected', match_id=match_id, turn_id=turn_id,
                                   observation_id=observation_id, proposed=commands, decisions=decisions)
                self._timeline('operator_orders_rejected', current, commands=commands, decisions=decisions)
                return {'accepted': False, 'decisions': decisions}
            discarded = copy.deepcopy(self.pending)
            self.pending = normalized['commands']
            self.journal.write('operator_orders_override', match_id=match_id, turn_id=turn_id,
                               observation_id=observation_id, proposed=commands, discarded_agent_orders=discarded)
            self._timeline('operator_orders_override', current, commands=commands, discarded_agent_orders=discarded)
            self.event_detector.sequence += 1
            event = {'seq': self.event_detector.sequence, 'match_id': match_id, 'turn_id': turn_id,
                     'observation_id': observation_id, 'tick': current['tick'], 'previous_observation_tick': None,
                     'type': 'operator_orders_override', 'source': 'operator', 'status': 'operator_requested',
                     'details': {'commands': copy.deepcopy(normalized['commands']),
                                 'discarded_agent_orders': discarded,
                                 'note': 'Operator requested this replacement; inspect orders_sent and the next aggregate result.'}}
            self.events.append(event)
            self.journal.write('game_event', data=event)
            return {'accepted': True, 'result': self._send_locked(current, error='operator override')}

    def submit(self, match_id, turn_id, observation_id, request_id, commands):
        with self.lock:
            current = self._turn(match_id, turn_id, observation_id)
            if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
                raise ValueError('request_id must be a non-empty string of at most 128 characters')
            if not isinstance(commands, list) or len(commands) > 64:
                raise ValueError('commands must be an array of at most 64 items')
            if request_id in self.submissions:
                old_commands, result = self.submissions[request_id]
                if commands != old_commands:
                    raise ValueError('request_id was already used with different commands')
                return copy.deepcopy(result)
            if len(self.submissions) >= 128 or len(self.pending) + len(commands) > 64:
                raise ValueError('turn submission limit reached')
            offset = len(self.pending)
            proposed = self.pending + copy.deepcopy(commands)
            normalized, decisions = OrderValidator.validate(current['observation'], {'commands': proposed})
            new_decisions = copy.deepcopy(decisions[offset:])
            for index, decision in enumerate(new_decisions):
                decision['index'] = index
            result = {'match_id': match_id, 'turn_id': turn_id, 'observation_id': observation_id,
                      'request_id': request_id, 'status': 'queued_at_bridge',
                      'decisions': new_decisions}
            # Rejected proposals are not queued and can be corrected in a later call.
            self.pending = normalized['commands']
            self.submissions[request_id] = (copy.deepcopy(commands), copy.deepcopy(result))
            self.journal.write('submission', **result, proposed=commands)
            rejection = self.event_detector.bridge_rejections(current, new_decisions)
            if rejection:
                self.events.append(rejection)
                self.journal.write('game_event', data=rejection)
            return result

    def finish_turn(self, match_id, turn_id, observation_id, discard_orders=False):
        with self.lock:
            if match_id != self.manager.match_id:
                raise ValueError('wrong match_id')
            key = (turn_id, observation_id)
            if key in self.manager.results:
                return copy.deepcopy(self.manager.results[key])
            current = self._turn(match_id, turn_id, observation_id)
            if discard_orders:
                self.pending = []
            return self._send_locked(current, error='orders discarded by controller' if discard_orders else '')

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            if self.manager.state not in ('completed', 'failed', 'stopped'):
                self.manager.finish('stopped', error='MCP connection closed')
            self.ready.set()
            if self.arena.process.poll() is None:
                self.arena.process.terminate()
        self.thread.join()
        self.run_log.close()
        self.journal.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--transport', choices=('stdio', 'streamable-http'), default='stdio')
    parser.add_argument('--http-port', type=int, default=18792)
    parser.add_argument('--token-file', type=Path, help='private bearer-token file; required for HTTP')
    parser.add_argument('--control-socket', type=Path, help='private local control socket for the command center')
    parser.add_argument('--arena', type=Path, default=Path.home() / '.local/bin/nanolathe-llm-arena')
    parser.add_argument('--output-dir', type=Path, default=Path.home() / 'ta-llm-experiments')
    parser.add_argument('--experience-store', type=Path, default=DEFAULT_STORE)
    parser.add_argument('--game-knowledge', type=Path,
                        default=Path(__file__).resolve().parent.parent / 'data/game-knowledge/coreprime.json')
    parser.add_argument('--provider', default='')
    parser.add_argument('--model', default='')
    parser.add_argument('--map', default='The Pass')
    parser.add_argument('--seed', type=int, default=1234)
    parser.add_argument('--ticks', type=int, default=18000)
    parser.add_argument('--unlimited', action='store_true', help='play without a tick limit')
    parser.add_argument('--live', action='store_true', help='publish live map frames to stderr')
    parser.add_argument('--interval', type=int, default=900)
    parser.add_argument('--trace-every', type=int, default=300)
    parser.add_argument('--turn-timeout', type=float, default=120)
    parser.add_argument('--level', choices=('easy', 'medium', 'hard'), default='hard')
    parser.add_argument('--opponent', choices=('retail', 'scripted', 'utility', 'tactics', 'util+tac'), default='retail')
    parser.add_argument('--opponent-persona', choices=('easy', 'medium', 'hard', 'max'), default='hard')
    args = parser.parse_args()
    if args.seed < 0 or min(args.ticks, args.interval, args.trace_every, args.turn_timeout) <= 0:
        parser.error('seed must be nonnegative and intervals, ticks and timeout must be positive')
    if not 1 <= args.http_port <= 65535:
        parser.error('http-port must be between 1 and 65535')
    token = None
    if args.transport == 'streamable-http':
        if args.token_file is None:
            parser.error('--token-file is required for HTTP')
        token_path = args.token_file.expanduser()
        if token_path.stat().st_mode & 0o077:
            parser.error('token file must not be accessible to group or others')
        token = token_path.read_text(encoding='utf-8').strip()
        if len(token) < 32 or not token.isascii() or not token.isprintable() or ' ' in token:
            parser.error('token must be at least 32 printable ASCII characters without spaces')
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError:
        parser.error('MCP SDK is missing; install requirements-mcp.txt')
    # DSH probes stdio servers in a disposable process before connecting.
    # Defer the match until a tool is called, so discovery cannot start a game.
    runtime = None
    runtime_lock = threading.Lock()
    shutting_down = False

    class ExpectedClosedStreamFilter(logging.Filter):
        def filter(self, record):
            if (record.name == 'mcp.server.streamable_http' and
                    record.getMessage() == 'Error in standalone SSE writer' and record.exc_info and
                    type(record.exc_info[1]).__name__ == 'ClosedResourceError' and
                    (shutting_down or (runtime is not None and runtime.manager.state in
                                       ('completed', 'failed', 'stopped')))):
                return False
            return True

    logging.getLogger('mcp.server.streamable_http').addFilter(ExpectedClosedStreamFilter())

    def get_runtime():
        nonlocal runtime
        with runtime_lock:
            if runtime is None:
                runtime = MatchRuntime(args)
            return runtime

    mcp = FastMCP('TA match bridge', host='127.0.0.1', port=args.http_port)

    def journal_tool(func):
        @functools.wraps(func)
        def wrapped(*arguments, **keywords):
            bridge = get_runtime()
            try:
                result = func(*arguments, **keywords)
            except Exception as exc:
                with bridge.lock:
                    bridge.journal.write('tool_call', match_id=bridge.manager.match_id,
                                         tool=func.__name__, arguments=keywords, error=str(exc))
                raise
            with bridge.lock:
                bridge.journal.write('tool_call', match_id=bridge.manager.match_id,
                                     tool=func.__name__, arguments=keywords, result=result)
            return result
        return wrapped

    @mcp.tool()
    @journal_tool
    def get_observation() -> dict:
        """Return the latest player observation, or the match state while no turn is open."""
        return get_runtime().observation()

    @mcp.tool()
    @journal_tool
    def submit_orders(match_id: str, turn_id: int, observation_id: str,
                      request_id: str, commands: list[dict]) -> dict:
        """Queue commands for an open turn. Each command uses kind and actor; build uses product, x, z, spot; produce uses product, count; move uses x, z; attack uses target. Reuse request_id only for identical retries."""
        return get_runtime().submit(match_id, turn_id, observation_id, request_id, commands)

    @mcp.tool()
    @journal_tool
    def finish_turn(match_id: str, turn_id: int, observation_id: str, discard_orders: bool = False) -> dict:
        """Send queued orders once; discard_orders sends an empty fallback batch instead."""
        return get_runtime().finish_turn(match_id, turn_id, observation_id, discard_orders)

    @mcp.tool()
    @journal_tool
    def read_match_memory() -> dict:
        """Read bounded commander memory and timestamped observation-derived contact history."""
        return get_runtime().read_memory()

    @mcp.tool()
    @journal_tool
    def take_operator_instructions(match_id: str, turn_id: int, observation_id: str) -> dict:
        """Return operator instructions delivered to the current turn; repeated reads return the same entries."""
        return get_runtime().take_instructions(match_id, turn_id, observation_id)

    @mcp.tool()
    @journal_tool
    def acknowledge_operator_instructions(match_id: str, turn_id: int, instruction_ids: list[str]) -> dict:
        """Record that the coordinator sent these claimed operator instructions to DSH."""
        return get_runtime().acknowledge_instructions(match_id, turn_id, instruction_ids)

    @mcp.tool()
    @journal_tool
    def record_agent_summary(match_id: str, turn_id: int, observation_id: str, text: str) -> dict:
        """Record the commander's public turn summary for the operator; it remains an unverified model statement."""
        return get_runtime().agent_summary(match_id, turn_id, observation_id, text)

    @mcp.tool()
    @journal_tool
    def update_match_memory(match_id: str, turn_id: int, observation_id: str,
                            expected_version: int, changes: dict) -> dict:
        """Update only fields you want to change; read memory first and use its version. objective is a string; plan, assignments, tasks and strategy_changes are arrays of strings. known_events, hypotheses and enemy_hypotheses entries use {tick, text}; omit source and status. known_events are agent-reported and unverified; put uncertain explanations in hypotheses. Each text is 1–300 characters and tick cannot exceed the current tick. Arrays replace previous values. Historical contacts cannot be edited."""
        return get_runtime().update_memory(match_id, turn_id, observation_id, expected_version, changes)

    @mcp.tool()
    @journal_tool
    def get_units(unit_type: str = '', built: bool | None = None) -> dict:
        """List own units in the current observation, optionally filtered by type and completion."""
        obs = get_runtime().observation()
        units = [u for u in obs.get('units', []) if (not unit_type or u.get('type', '').lower() == unit_type.lower())
                 and (built is None or u.get('built') == built)]
        return {'state': obs['state'], 'turn_id': obs.get('turn_id'), 'units': units}

    @mcp.tool()
    @journal_tool
    def get_enemy_contacts() -> dict:
        """List contacts in the current player observation; absence does not mean destruction."""
        obs = get_runtime().observation()
        return {'state': obs['state'], 'turn_id': obs.get('turn_id'), 'last_seen_tick': obs.get('tick'),
                'contacts': obs.get('enemies', [])}

    @mcp.tool()
    @journal_tool
    def get_build_options(actor: int) -> dict:
        """List the build options of a currently observed own unit."""
        obs = get_runtime().observation()
        unit = next((u for u in obs.get('units', []) if u.get('id') == actor), None)
        if unit is None:
            raise ValueError('own unit not found in current observation')
        return {'turn_id': obs.get('turn_id'), 'actor': actor, 'options': unit.get('build_options', [])}

    @mcp.tool()
    @journal_tool
    def get_unit_info(unit_type: str) -> dict:
        """Catalog details for an own unit, available product, or currently visible enemy.

        The external original-game guide may differ from the installed game or mods.
        """
        if not isinstance(unit_type, str) or not 1 <= len(unit_type) <= 64:
            raise ValueError('unit_type must be a non-empty unit key')
        obs = get_runtime().observation()
        candidates = []
        for unit in obs.get('units', []):
            if unit.get('type', '').lower() == unit_type.lower():
                candidates.append(unit)
            candidates.extend(option for option in unit.get('build_options', [])
                              if option.get('key', '').lower() == unit_type.lower())
        candidates.extend(unit for unit in obs.get('enemies', [])
                          if unit.get('visible') and unit.get('type', '').lower() == unit_type.lower())
        if not candidates:
            return {'unit_type': unit_type, 'available': False,
                    'note': 'Not found among own units, available products, or currently visible contacts.'}
        candidate = max(candidates, key=lambda item: len(item))
        fields = ('key', 'type', 'name', 'description', 'role', 'roles', 'unknown_role_bits',
                  'metal', 'energy', 'air_dps', 'surface_dps', 'weapon_range', 'speed', 'reference_url')
        catalog = {key: candidate[key] for key in fields if key in candidate}
        if re.fullmatch(r'[A-Za-z0-9_]{1,32}', unit_type):
            catalog['reference_url'] = 'https://guide.coreprime.net/en/ta/units/' + unit_type.lower() + '/'
        return {'unit_type': unit_type, 'available': True,
                'catalog': catalog,
                'note': 'Active game catalogue; the optional original-game reference may not match mods.'}

    @mcp.tool()
    @journal_tool
    def get_strategy_guidance(topic: str = 'opening', limit: int = 4) -> dict:
        """Return concise, source-linked TA strategy notes; verify every suggestion in the active game."""
        bridge = get_runtime()
        result = bridge.game_knowledge.search(topic, limit)
        result['note'] = 'CORE PRIME is a reference for original TA 3.1c. Its facts may differ from Nanolathe or installed content; only current observations, active catalogue fields and bridge checks establish this match.'
        return result

    @mcp.tool()
    @journal_tool
    def get_map_info() -> dict:
        """Return public map information available to the player."""
        obs = get_runtime().observation()
        keys = ('state', 'turn_id', 'tick', 'map_width', 'map_height', 'home', 'start_positions', 'metal_spots')
        return {key: obs[key] for key in keys if key in obs}

    @mcp.tool()
    @journal_tool
    def get_recent_events(limit: int = 20, since_turn_id: int = 0, after_seq: int | None = None,
                          include_hypotheses: bool = False) -> dict:
        """Return player events; since_turn_id is inclusive. Use after_seq to page forward. Hypotheses are separate."""
        if not 1 <= limit <= 100 or since_turn_id < 0 or (after_seq is not None and after_seq < 0):
            raise ValueError('limit must be 1–100; since_turn_id and after_seq must be nonnegative')
        runtime = get_runtime()
        with runtime.lock:
            available = list(runtime.events)
            selected = [event for event in available if event['turn_id'] >= since_turn_id and (after_seq is None or event['seq'] > after_seq)]
            page = selected[:limit] if after_seq is not None else selected[-limit:]
            result = {'match_id': runtime.manager.match_id,
                      'events': copy.deepcopy(page),
                      'oldest_retained_seq': available[0]['seq'] if available else None,
                      'truncated_by_limit': len(selected) > limit,
                      'history_may_be_truncated': bool(available and available[0]['seq'] > 1)}
            if include_hypotheses:
                memory = runtime.memory.read(None)
                result['hypotheses'] = memory['enemy_hypotheses']
                result['general_hypotheses'] = memory['hypotheses']
            return result

    @mcp.tool()
    @journal_tool
    def get_order_results(limit: int = 20) -> dict:
        """Return aggregate engine results observed on later turns, not per-command confirmations."""
        if not 1 <= limit <= 100:
            raise ValueError('limit must be between 1 and 100')
        with get_runtime().lock:
            return {'results': copy.deepcopy(list(get_runtime().results)[-limit:])}

    @mcp.tool()
    @journal_tool
    def search_experience(map_name: str = '', side: str = '', opponent: str = '',
                          phase: str = '', topic: str = '', limit: int = 5) -> dict:
        """Find evidence-linked notes from earlier matches; these are not facts about this match."""
        bridge = get_runtime()
        selected_map = map_name or bridge.args.map
        selected_opponent = opponent or bridge.args.opponent
        lessons = bridge.experience.search(selected_map, side, selected_opponent, phase, topic, limit)
        return {'query': {'map': selected_map, 'side': side, 'opponent': selected_opponent,
                          'phase': phase, 'topic': topic},
                'lessons': lessons,
                'note': 'Past-match hypotheses only; not evidence about the current opponent or current state.'}

    def stop_on_sigterm(signum, frame):
        nonlocal shutting_down
        shutting_down = True
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop_on_sigterm)
    control_server = None
    try:
        if args.control_socket:
            class ControlHandler(socketserver.StreamRequestHandler):
                def handle(self):
                    try:
                        line = self.rfile.readline(32769)
                        if not line.endswith(b'\n') or len(line) > 32768:
                            raise ValueError('invalid request size')
                        request = json.loads(line)
                        if not isinstance(request, dict):
                            raise ValueError('invalid request')
                        operation = request.get('operation')
                        bridge = get_runtime()
                        if operation == 'status':
                            result = bridge.control_status()
                        elif operation == 'instruction':
                            result = bridge.add_instruction(request.get('text'))
                        elif operation == 'orders':
                            result = bridge.manual_orders(request.get('match_id'), request.get('turn_id'),
                                                          request.get('observation_id'), request.get('commands'))
                        else:
                            raise ValueError('unknown control operation')
                        response = {'ok': True, 'result': result}
                    except (ValueError, TypeError, KeyError) as exc:
                        response = {'ok': False, 'error': str(exc)}
                    self.wfile.write((json.dumps(response, ensure_ascii=False) + '\n').encode())
            class ControlServer(socketserver.ThreadingUnixStreamServer):
                daemon_threads = True
            # The parent directory is created privately by the launcher; never unlink an existing socket.
            control_server = ControlServer(str(args.control_socket), ControlHandler)
            os.chmod(args.control_socket, 0o600)
            threading.Thread(target=control_server.serve_forever, daemon=True).start()
        if args.transport == 'stdio':
            mcp.run(transport='stdio')
        else:
            import uvicorn
            app = mcp.streamable_http_app()

            async def authenticated(scope, receive, send):
                if scope['type'] == 'http':
                    headers = dict(scope.get('headers', []))
                    supplied = headers.get(b'authorization', b'')
                    expected = ('Bearer ' + token).encode('ascii')
                    if not hmac.compare_digest(supplied, expected):
                        await send({'type': 'http.response.start', 'status': 401,
                                    'headers': [(b'content-type', b'text/plain')]})
                        await send({'type': 'http.response.body', 'body': b'Unauthorized'})
                        return
                await app(scope, receive, send)

            uvicorn.run(authenticated, host='127.0.0.1', port=args.http_port, log_level='warning')
    finally:
        if control_server is not None:
            control_server.shutdown()
            control_server.server_close()
            args.control_socket.unlink(missing_ok=True)
        if runtime is not None:
            runtime.close()


if __name__ == '__main__':
    main()
