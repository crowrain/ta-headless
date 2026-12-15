"""Derive player-visible events from consecutive arena observations."""
import copy
import math


class ObservationEvents:
    """Produce observations and inferences without using the omniscient trace."""
    def __init__(self, stationary_ticks=900):
        self.previous = None
        self.stationary_ticks = stationary_ticks
        self.motion = {}
        self.production = {}
        self.idle = set()
        self.resource_status = {}
        self.sequence = 0

    def bridge_rejections(self, current, decisions):
        rejected = [item for item in decisions if not item['accepted']]
        if not rejected:
            return None
        self.sequence += 1
        return {'seq': self.sequence, 'match_id': current['match_id'],
                'turn_id': current['turn_id'], 'observation_id': current['observation_id'],
                'tick': current['tick'], 'previous_observation_tick': None,
                'type': 'orders_rejected_by_bridge', 'source': 'bridge_validation',
                'status': 'confirmed_rejection',
                'details': {'count': len(rejected), 'decisions': copy.deepcopy(rejected),
                            'note': 'These proposals were rejected before reaching the arena.'}}

    @staticmethod
    def _own_key(unit):
        return unit['id'], unit.get('generation', 0)

    @staticmethod
    def _visible(obs):
        return {c['id']: c for c in obs.get('enemies', []) if c.get('visible') and c.get('id')}

    @staticmethod
    def _blips(obs):
        return {(c['x'], c['z']) for c in obs.get('enemies', []) if not c.get('visible')}

    def observe(self, current, previous_turn=None, previous_actions=None):
        obs = current['observation']
        prior = self.previous
        tick, turn = current['tick'], current['turn_id']
        events = []

        def emit(kind, source, status, **details):
            self.sequence += 1
            events.append({'seq': self.sequence, 'match_id': current['match_id'],
                           'turn_id': turn, 'observation_id': current['observation_id'],
                           'tick': tick, 'previous_observation_tick': prior.get('tick') if prior else None,
                           'type': kind, 'source': source, 'status': status, 'details': details})

        units = {self._own_key(u): u for u in obs.get('units', [])}
        if prior is not None:
            old = {self._own_key(u): u for u in prior.get('units', [])}
            old_by_id = {u['id']: u for u in prior.get('units', [])}
            new_by_id = {u['id']: u for u in obs.get('units', [])}
            for command in previous_actions or []:
                if command.get('kind') != 'move':
                    continue
                before, after = old_by_id.get(command.get('actor')), new_by_id.get(command.get('actor'))
                if not before or not after or self._own_key(before) != self._own_key(after):
                    continue
                if any(type(value) is not int for value in (before.get('x'), before.get('z'), after.get('x'), after.get('z'), command.get('x'), command.get('z'))):
                    continue
                target = (command['x'], command['z'])
                start = (before['x'], before['z'])
                end = (after['x'], after['z'])
                emit('move_observation', 'observation_difference', 'observed_change',
                     id=after['id'], generation=after.get('generation', 0), start=start, end=end,
                     destination=target, displacement=round(math.dist(start, end)),
                     distance_before=round(math.dist(start, target)), distance_after=round(math.dist(end, target)),
                     note='Sampled positions after a move request, not proof of the route, failure, or final arrival. Check the batch result.')
            for key in sorted(units.keys() - old.keys()):
                unit = units[key]
                emit('own_unit_appeared', 'observation_difference', 'observed_change',
                     id=key[0], generation=key[1], unit_type=unit.get('type'), built=unit.get('built'))
            for key in sorted(old.keys() - units.keys()):
                unit = old[key]
                emit('own_unit_disappeared', 'observation_difference', 'observed_change',
                     id=key[0], generation=key[1], unit_type=unit.get('type'),
                     note='Absent from the current own-unit list; the reason is not established.')
            for key in sorted(old.keys() & units.keys()):
                if old[key].get('built') is False and units[key].get('built') is True:
                    emit('own_unit_completed', 'observation_difference', 'observed_change',
                         id=key[0], generation=key[1], unit_type=units[key].get('type'))
            before, after = self._visible(prior), self._visible(obs)
            for contact_id in sorted(after.keys() - before.keys()):
                c = after[contact_id]
                emit('visible_contact_appeared', 'observation_difference', 'visibility_change',
                     id=contact_id, unit_type=c.get('type'), x=c['x'], z=c['z'],
                     note='Enemy handle has no generation in the observation.')
            for contact_id in sorted(before.keys() - after.keys()):
                c = before[contact_id]
                emit('visible_contact_lost', 'observation_difference', 'visibility_change',
                     id=contact_id, last_seen_tick=prior['tick'], x=c['x'], z=c['z'],
                     note='Loss of visibility does not establish destruction.')
            before_blips, after_blips = self._blips(prior), self._blips(obs)
            for kind, positions in (('sensor_blip_appeared', after_blips - before_blips),
                                    ('sensor_blip_disappeared', before_blips - after_blips)):
                for x, z in sorted(positions):
                    emit(kind, 'observation_difference', 'visibility_change', x=x, z=z,
                         note='Radar or sonar blip has no stable identity; a position change may produce both events.')
            aggregate = obs.get('last_result')
            if isinstance(aggregate, dict) and any(aggregate.get(k, 0) for k in ('Failed', 'Stale', 'DroppedAPM')):
                emit('order_batch_rejected', 'arena_aggregate', 'reported_aggregate',
                     submitted_turn_id=previous_turn, result=copy.deepcopy(aggregate),
                     note='Aggregate for the previous batch; not an individual order confirmation.')

        if prior is None:
            for contact_id, c in sorted(self._visible(obs).items()):
                emit('visible_contact_appeared', 'observation', 'observed_value',
                     id=contact_id, unit_type=c.get('type'), x=c['x'], z=c['z'],
                     note='Visible in the first observation; the earlier appearance time is unknown.')
            for x, z in sorted(self._blips(obs)):
                emit('sensor_blip_appeared', 'observation', 'observed_value', x=x, z=z,
                     note='Present in the first observation; radar or sonar blips have no stable identity.')

        for name in ('metal', 'energy'):
            resource = obs.get(name)
            if not isinstance(resource, dict):
                continue
            stock, cap = resource.get('Stock'), resource.get('Cap')
            if not isinstance(stock, (int, float)) or not isinstance(cap, (int, float)) or cap <= 0:
                continue
            ratio = stock / cap
            status = 'low' if ratio <= 0.1 else 'near_capacity' if ratio >= 0.9 else 'normal'
            before = self.resource_status.get(name)
            if status != before and (status != 'normal' or before is not None):
                emit('resource_level_changed', 'observation', 'observed_value', resource=name,
                     level=status, previous_level=before, stock=stock, capacity=cap,
                     note='Thresholds are 10% and 90%; this is a snapshot, not a production or spending total.')
            self.resource_status[name] = status

        idle_code = obs.get('order_codes', {}).get('idle')
        # build_options alone cannot distinguish a factory from a mobile constructor.
        idle = {key for key, unit in units.items()
                if idle_code is not None and unit.get('built') is True and unit.get('build_options')
                and unit.get('order') == idle_code and unit.get('queue') == 0}
        for key in sorted(idle - self.idle):
            unit = units[key]
            emit('idle_producer_or_builder', 'observation', 'heuristic', id=key[0], generation=key[1],
                 unit_type=unit.get('type'),
                 note='Idle unit has build options; it may be a factory or a mobile builder.')
        self.idle = idle

        codes = obs.get('order_codes', {})
        nonmovement_codes = {v for k, v in codes.items() if k in ('idle', 'build', 'get_built')}
        new_motion = {}
        for key, unit in units.items():
            position, order = (unit.get('x'), unit.get('z')), unit.get('order')
            if order is None or order in nonmovement_codes or None in position:
                continue
            old_motion = self.motion.get(key)
            if old_motion and old_motion['position'] == position and old_motion['order'] == order:
                motion = dict(old_motion)
            else:
                motion = {'position': position, 'order': order, 'since_tick': tick, 'reported': False}
            if tick - motion['since_tick'] >= self.stationary_ticks and not motion['reported']:
                emit('stationary_with_active_order', 'observation_difference', 'heuristic',
                     id=key[0], generation=key[1], unit_type=unit.get('type'), x=position[0], z=position[1],
                     order=order, unchanged_since_tick=motion['since_tick'],
                     note='Same position and order in sampled observations; the unit may have moved between samples or be stationary by design.')
                motion['reported'] = True
            new_motion[key] = motion
        self.motion = new_motion
        # A factory remaining in a build order may be working, blocked, or resource-starved.
        new_production = {}
        build_code = codes.get('build')
        for key, unit in units.items():
            if ('factory' not in unit.get('roles', []) or build_code is None or
                    unit.get('order') != build_code or not unit.get('built')):
                continue
            previous = self.production.get(key)
            start = previous['since_tick'] if previous else tick
            reported = previous['reported'] if previous else False
            if tick - start >= self.stationary_ticks * 2 and not reported:
                emit('factory_order_continues', 'observation_difference', 'heuristic',
                     id=key[0], generation=key[1], unit_type=unit.get('type'),
                     unchanged_since_tick=start, queue=unit.get('queue'),
                     note='Factory retained a build order across sampled observations. Progress and output attribution are unavailable; this does not prove a blockage.')
                reported = True
            new_production[key] = {'since_tick': start, 'reported': reported}
        self.production = new_production
        self.previous = copy.deepcopy(obs)
        return events
