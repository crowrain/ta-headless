"""Curated, source-linked TA strategy guidance with explicit applicability limits."""
import json
from pathlib import Path


DEFAULT_PATH = Path(__file__).resolve().parent.parent / 'data/game-knowledge/coreprime.json'
TOPICS = {'opening', 'economy', 'build', 'scouting', 'combat', 'all'}
MAX_LIMIT = 8


class GameKnowledge:
    def __init__(self, path=DEFAULT_PATH):
        self.path = Path(path)

    def entries(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f'cannot load strategy reference {self.path}: {exc}') from exc
        if not isinstance(data, dict) or data.get('schema_version') != 1:
            raise ValueError('unsupported strategy reference schema')
        entries = data.get('entries')
        if not isinstance(entries, list):
            raise ValueError('strategy reference entries must be a list')
        seen = set()
        validated = []
        for item in entries:
            if not isinstance(item, dict):
                raise ValueError('strategy reference entry must be an object')
            key = item.get('id')
            topics = item.get('topics')
            if not isinstance(key, str) or not key or key in seen:
                raise ValueError('strategy reference IDs must be unique non-empty strings')
            if not isinstance(topics, list) or not topics or any(topic not in TOPICS - {'all'} for topic in topics):
                raise ValueError(f'invalid topics for strategy reference {key}')
            for field, max_length in (('title', 120), ('advice', 1200), ('caveat', 600)):
                value = item.get(field)
                if not isinstance(value, str) or not value.strip() or len(value) > max_length:
                    raise ValueError(f'invalid {field} for strategy reference {key}')
            source = item.get('source')
            if not isinstance(source, str) or not source.startswith('https://guide.coreprime.net/en/ta/'):
                raise ValueError(f'invalid source URL for strategy reference {key}')
            seen.add(key)
            validated.append(item)
        return data, validated

    def search(self, topic='opening', limit=4):
        if topic not in TOPICS:
            raise ValueError('topic must be opening, economy, build, scouting, combat or all')
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f'limit must be between 1 and {MAX_LIMIT}')
        data, entries = self.entries()
        selected = entries if topic == 'all' else [item for item in entries if topic in item['topics']]
        return {
            'reference': data.get('reference', 'TA strategy reference'),
            'reference_scope': data.get('reference_scope', ''),
            'topic': topic,
            'guidance': [{key: item[key] for key in ('id', 'title', 'advice', 'source', 'caveat')}
                         for item in selected[:limit]],
            'authority': 'Use the active game catalogue, current observation and bridge validation as the authority for this match.',
        }
