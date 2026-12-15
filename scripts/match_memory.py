"""Bounded commander memory and observation-derived contact history for one match."""
import copy
import json
import os
from pathlib import Path


class MatchMemory:
    MAX_BYTES = 16384
    MAX_CONTACTS = 40
    LIST_LIMITS = {'plan': 12, 'assignments': 20, 'tasks': 12, 'strategy_changes': 8,
                   'known_events': 20, 'hypotheses': 12, 'enemy_hypotheses': 12}

    def __init__(self, path, match_id):
        self.path = Path(path)
        self.match_id = match_id
        self.data = {'match_id': match_id, 'version': 0, 'updated_tick': None,
                     'objective': '', 'plan': [], 'assignments': [], 'tasks': [],
                     'strategy_changes': [], 'known_events': [], 'hypotheses': [], 'enemy_hypotheses': [],
                     'contact_history': []}
        self._save(self.data)

    def _save(self, data):
        encoded = (json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        if len(encoded) > self.MAX_BYTES:
            raise ValueError(f'memory exceeds {self.MAX_BYTES} bytes; summarize or remove old entries')
        temp = self.path.with_name(self.path.name + '.tmp')
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'wb') as file:
            file.write(encoded)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, self.path)
        self.data = data

    @staticmethod
    def _contact_key(contact):
        # Radar blips carry no handle; coordinates identify a sighting, not a unit.
        if contact.get('visible') and contact.get('id'):
            return f"unit:{contact['id']}"
        return f"radar:{contact['x']}:{contact['z']}"

    def record_observation(self, observation):
        contacts = {item['contact_key']: item for item in self.data['contact_history']}
        for contact in observation.get('enemies', []):
            key = self._contact_key(contact)
            contacts[key] = {'contact_key': key, 'id': contact['id'], 'x': contact['x'], 'z': contact['z'],
                'type': contact.get('type', 'unknown'), 'last_seen_tick': observation['tick'],
                'source': 'direct_visibility' if contact.get('visible') else 'radar_or_sonar',
                'status': 'observed'}
        ordered = sorted(contacts.values(), key=lambda item: (-item['last_seen_tick'], item['contact_key']))
        data = copy.deepcopy(self.data)
        data['contact_history'] = ordered[:self.MAX_CONTACTS]
        # Reserve space for changing contacts; trim old observations before losing a live match.
        while True:
            try:
                self._save(data)
                break
            except ValueError:
                if not data['contact_history']:
                    raise
                data['contact_history'].pop()

    def read(self, current):
        data = copy.deepcopy(self.data)
        observation = current['observation'] if current else {}
        current_contacts = {self._contact_key(c): c for c in observation.get('enemies', [])}
        for item in data['contact_history']:
            contact = current_contacts.get(item['contact_key'])
            item['currently_detected'] = contact is not None
            item['currently_visible'] = bool(contact and contact.get('visible'))
        for field in ('hypotheses', 'enemy_hypotheses'):
            for item in data[field]:
                item.update(source='model_inference', status='hypothesis')
        for item in data['known_events']:
            item.update(source='agent_reported', status='unverified')
        data['current_tick'] = observation.get('tick')
        data['memory_notice'] = ('known_events are agent-reported and unverified, not independently confirmed. '
                                 'Plans and assignments are agent intentions. Inferences belong in hypotheses; '
                                 'consult observations and bridge events for evidence.')
        data['contact_history_notice'] = ('Historical observations, not current targets. '
                                          'Sensor blips have no stable unit identity; only currently visible contacts can be attacked.')
        return data

    def update(self, expected_version, changes, tick):
        if type(expected_version) is not int or expected_version != self.data['version']:
            raise ValueError('memory version conflict; read_match_memory and retry')
        if not isinstance(changes, dict) or not changes:
            raise ValueError('changes must be a non-empty object')
        allowed = {'objective', *self.LIST_LIMITS}
        if set(changes) - allowed:
            raise ValueError('unknown or immutable memory field: ' + ', '.join(sorted(set(changes) - allowed)))
        data = copy.deepcopy(self.data)
        for key, value in changes.items():
            if key == 'objective':
                if not isinstance(value, str) or len(value) > 500:
                    raise ValueError('objective must be a string of at most 500 characters')
            else:
                if not isinstance(value, list) or len(value) > self.LIST_LIMITS[key]:
                    raise ValueError(f'{key} must be an array of at most {self.LIST_LIMITS[key]} entries')
                if key in ('known_events', 'hypotheses', 'enemy_hypotheses'):
                    for entry in value:
                        if (not isinstance(entry, dict) or not {'tick', 'text'} <= set(entry) or
                                set(entry) - {'tick', 'text', 'source', 'status'}):
                            raise ValueError(f'{key} entries must contain tick and text')
                        expected = (('model_inference', 'hypothesis') if key in ('hypotheses', 'enemy_hypotheses')
                                    else ('agent_reported', 'unverified'))
                        if (entry.get('source', expected[0]), entry.get('status', expected[1])) != expected:
                            raise ValueError(f'{key} source and status cannot be changed')
                        if type(entry['tick']) is not int or not 0 <= entry['tick'] <= tick:
                            raise ValueError(f'{key} entry tick must be between zero and current tick')
                        if not isinstance(entry['text'], str) or not 1 <= len(entry['text']) <= 300:
                            raise ValueError(f'{key} entry text must be 1–300 characters')
                    value = [{'tick': item['tick'], 'text': item['text']} for item in value]
                elif any(not isinstance(item, str) or not 1 <= len(item) <= 300 for item in value):
                    raise ValueError(f'{key} entries must be strings of 1–300 characters')
            data[key] = copy.deepcopy(value)
        data['version'] += 1
        data['updated_tick'] = tick
        self._save(data)
        return self.read(None)
