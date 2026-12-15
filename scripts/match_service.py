"""In-process match service for the existing TA_OBS / TA_ACT arena protocol."""
import copy
import json
import os
import subprocess
import uuid


class ArenaProcess:
    def __init__(self, command, live=False):
        env = os.environ.copy()
        if live:
            env['TA_LIVE_FRAMES'] = '1'
        else:
            env.pop('TA_LIVE_FRAMES', None)
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True, bufsize=1, env=env)

    def lines(self):
        return self.process.stdout

    def send(self, actions):
        self.process.stdin.write('TA_ACT ' + json.dumps(actions, separators=(',', ':')) + '\n')
        self.process.stdin.flush()

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
        return self.process.wait()


class ObservationStore:
    def __init__(self):
        self.current = None

    def put(self, match_id, turn_id, observation):
        self.current = {'match_id': match_id, 'turn_id': turn_id,
                        'observation_id': str(uuid.uuid4()), 'tick': observation['tick'],
                        'observation': copy.deepcopy(observation)}
        return copy.deepcopy(self.current)

    def get(self):
        return copy.deepcopy(self.current)


class OrderValidator:
    """Validate the subset of arena commands visible in the player's observation.

    Acceptance means only that a command can be sent to the arena. The engine can
    still reject it, reporting aggregate results on a later observation.
    """
    @staticmethod
    def validate(observation, actions):
        if not isinstance(actions, dict) or not isinstance(actions.get('commands'), list):
            raise ValueError('expected an object with a commands array')
        units = {u['id']: u for u in observation.get('units', [])}
        enemies = {e['id']: e for e in observation.get('enemies', []) if e.get('visible')}
        spots = {s['index'] for s in observation.get('metal_spots', [])}
        width, height = observation['map_width'], observation['map_height']
        used, accepted, results = set(), [], []
        def integer(value, low, high):
            return type(value) is int and low <= value <= high
        for index, command in enumerate(actions['commands']):
            reason = None
            normalized = None
            if index >= 8:
                reason = 'batch limit is 8 commands'
            elif not isinstance(command, dict):
                reason = 'command must be an object'
            else:
                actor, kind = command.get('actor'), command.get('kind')
                if not integer(actor, 0, 4294967295):
                    reason = 'invalid actor'
                elif actor in used:
                    reason = 'actor already used in this batch'
                else:
                    # Match the Go bridge: even an invalid first command consumes the actor.
                    used.add(actor)
                    unit = units.get(actor)
                    if not unit or not unit.get('built'):
                        reason = 'actor is not an owned completed unit'
                    elif kind not in ('build', 'produce', 'move', 'attack'):
                        reason = 'unknown command kind'
                    else:
                        normalized = {'kind': kind, 'actor': actor}
                        if kind in ('build', 'produce'):
                            product = command.get('product')
                            options = {p['key'].lower(): p['key'] for p in unit.get('build_options', [])}
                            if not isinstance(product, str) or product.lower() not in options:
                                reason = 'product is not available to actor'
                            else:
                                normalized['product'] = options[product.lower()]
                        if not reason and kind in ('build', 'move'):
                            x, z = command.get('x', 0), command.get('z', 0)
                            if not integer(x, 0, width - 1) or not integer(z, 0, height - 1):
                                reason = 'coordinates are outside the map or invalid'
                            else:
                                normalized.update(x=x, z=z)
                        if not reason and kind == 'build':
                            spot = command.get('spot', 0)
                            if type(spot) is not int or (spot != -1 and spot not in spots):
                                reason = 'spot is not available in the observation'
                            else:
                                normalized['spot'] = spot
                        if not reason and kind == 'produce':
                            count = command.get('count', 0)
                            if not integer(count, 1, 10):
                                reason = 'count must be an integer from 1 to 10'
                            else:
                                normalized['count'] = count
                        if not reason and kind == 'attack':
                            target = command.get('target', 0)
                            if not integer(target, 1, 4294967295) or target not in enemies:
                                reason = 'target is not currently visible'
                            elif ('air' in enemies[target].get('roles', []) and
                                  type(unit.get('air_dps')) is int and unit['air_dps'] == 0):
                                reason = 'the active unit catalog reports no anti-air damage for this actor'
                            else:
                                normalized['target'] = target
            if reason:
                results.append({'index': index, 'accepted': False, 'reason': reason})
            else:
                accepted.append(normalized)
                results.append({'index': index, 'accepted': True, 'command': normalized})
        return {'commands': accepted}, results


class MatchJournal:
    def __init__(self, path):
        self.file = path.open('w', encoding='utf-8')

    def write(self, event, **fields):
        self.file.write(json.dumps({'event': event, **fields}, ensure_ascii=False) + '\n')
        self.file.flush()

    def close(self):
        self.file.close()


class LivePublisher:
    """Forward arena output unchanged to the existing launcher and UI."""
    def publish(self, line):
        print(line, end='', flush=True)


class MatchManager:
    def __init__(self, arena, journal, match_id=None):
        self.arena, self.journal = arena, journal
        self.match_id = match_id or str(uuid.uuid4())
        self.state = 'created'
        self.turn_id = 0
        self.observations = ObservationStore()
        self.results = {}
        self._transition('starting')

    def _transition(self, state):
        self.state = state
        self.journal.write('state', match_id=self.match_id, state=state)

    def observe(self, observation):
        if self.state not in ('starting', 'applying_orders'):
            raise RuntimeError('cannot receive observation in state ' + self.state)
        self.turn_id += 1
        current = self.observations.put(self.match_id, self.turn_id, observation)
        self._transition('waiting_for_agent')
        self.journal.write('observation', **current)
        return current

    def submit(self, match_id, turn_id, observation_id, actions, error=''):
        key = (turn_id, observation_id)
        if match_id != self.match_id:
            raise ValueError('wrong match_id')
        if key in self.results:
            return copy.deepcopy(self.results[key])
        current = self.observations.get()
        if (self.state != 'waiting_for_agent' or current is None or
                turn_id != current['turn_id'] or observation_id != current['observation_id']):
            raise ValueError('observation is not the current turn')
        normalized, decisions = OrderValidator.validate(current['observation'], actions)
        self._transition('applying_orders')
        self.journal.write('orders', match_id=match_id, turn_id=turn_id,
                           observation_id=observation_id, tick=current['tick'],
                           proposed=actions, queued=normalized, decisions=decisions, error=error)
        # Never retry automatically after a write: even a failed flush may have
        # reached the arena. A failed match must be recovered explicitly.
        try:
            self.arena.send(normalized)
        except (OSError, ValueError) as exc:
            self.journal.write('error', match_id=match_id, turn_id=turn_id, error=str(exc))
            self._transition('failed')
            raise
        result = {'match_id': match_id, 'turn_id': turn_id, 'observation_id': observation_id,
                  'actions': normalized, 'decisions': decisions, 'status': 'sent_to_arena'}
        self.results[key] = copy.deepcopy(result)
        self.journal.write('orders_sent', **result)
        return result

    def finish(self, state, exit_code=None, error=''):
        if state not in ('completed', 'failed', 'stopped'):
            raise ValueError('invalid final state')
        self.journal.write('finish', match_id=self.match_id, state=state,
                           exit_code=exit_code, error=error)
        self._transition(state)
