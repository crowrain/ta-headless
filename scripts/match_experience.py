#!/usr/bin/env python3
"""Append-only, evidence-linked strategy notes from previous TA matches."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import threading
from datetime import datetime, timezone


DEFAULT_STORE = Path(__file__).resolve().parent.parent / 'data/experience/lessons.jsonl'
STATUSES = {'hypothesis', 'supported', 'contradicted', 'retired'}
CONFIDENCE = {'low', 'medium', 'high'}
CONDITION_FIELDS = {'map', 'side', 'opponent', 'phase'}
_thread_lock = threading.Lock()


def validate_lesson(item):
    if not isinstance(item, dict):
        raise ValueError('lesson must be a JSON object')
    lesson_id = item.get('id')
    if not isinstance(lesson_id, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', lesson_id):
        raise ValueError('id must contain 1–80 letters, digits, dot, underscore or hyphen')
    if item.get('status') not in STATUSES:
        raise ValueError('status must be hypothesis, supported, contradicted or retired')
    conditions = item.get('conditions')
    if not isinstance(conditions, dict) or set(conditions) - CONDITION_FIELDS:
        raise ValueError('conditions may contain only map, side, opponent and phase')
    for key, value in conditions.items():
        if not isinstance(value, str) or not value.strip() or len(value) > 80:
            raise ValueError(f'conditions.{key} must be a non-empty string of at most 80 characters')
    text = item.get('lesson')
    if not isinstance(text, str) or not text.strip() or len(text) > 1200:
        raise ValueError('lesson must be a non-empty string of at most 1200 characters')
    evidence = item.get('evidence')
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 20:
        raise ValueError('evidence must contain 1–20 event references')
    cleaned_evidence = []
    for ref in evidence:
        if not isinstance(ref, dict) or not isinstance(ref.get('match_id'), str) or not ref['match_id']:
            raise ValueError('each evidence reference needs a match_id')
        clean = {'match_id': ref['match_id']}
        for key in ('turn_id', 'tick'):
            value = ref.get(key)
            if value is not None:
                if type(value) is not int or value < 0:
                    raise ValueError(f'evidence {key} must be a nonnegative integer')
                clean[key] = value
        event = ref.get('event')
        if event is not None:
            if not isinstance(event, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', event):
                raise ValueError('evidence event must be a short event name')
            clean['event'] = event
        if not any(key in clean for key in ('turn_id', 'tick', 'event')):
            raise ValueError('each evidence reference needs turn_id, tick or event')
        cleaned_evidence.append(clean)
    sample_size = item.get('sample_size')
    if type(sample_size) is not int or not 1 <= sample_size <= 100000:
        raise ValueError('sample_size must be a positive integer')
    confidence = item.get('confidence')
    if confidence not in CONFIDENCE:
        raise ValueError('confidence must be low, medium or high')
    next_check = item.get('next_check', '')
    if not isinstance(next_check, str) or len(next_check) > 500:
        raise ValueError('next_check must be a string of at most 500 characters')
    topics = item.get('topics', [])
    if not isinstance(topics, list) or len(topics) > 8 or any(
            not isinstance(topic, str) or not topic.strip() or len(topic) > 40 for topic in topics):
        raise ValueError('topics must be up to 8 short strings')
    return {'id': lesson_id, 'status': item['status'], 'conditions': conditions,
            'lesson': text.strip(), 'evidence': cleaned_evidence, 'sample_size': sample_size,
            'confidence': confidence, 'next_check': next_check.strip(),
            'topics': [topic.strip().lower() for topic in topics]}


class ExperienceStore:
    def __init__(self, path=DEFAULT_STORE):
        self.path = Path(path).expanduser()

    def latest(self):
        items = {}
        if not self.path.is_file():
            return items
        with self.path.open(encoding='utf-8') as file:
            for line_number, line in enumerate(file, 1):
                try:
                    item = json.loads(line)
                    lesson = validate_lesson(item)
                    lesson['revision'] = item.get('revision', 1)
                    lesson['created_at'] = item.get('created_at', '')
                    items[lesson['id']] = lesson
                except (json.JSONDecodeError, ValueError) as exc:
                    raise ValueError(f'invalid experience entry at {self.path}:{line_number}: {exc}') from exc
        return items

    def upsert(self, item):
        lesson = validate_lesson(item)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _thread_lock, self.path.open('a+', encoding='utf-8') as file:
            fcntl.flock(file.fileno(), fcntl.LOCK_EX)
            try:
                file.seek(0)
                current = {}
                for line in file:
                    try:
                        previous = json.loads(line)
                        if isinstance(previous, dict) and isinstance(previous.get('id'), str):
                            current[previous['id']] = previous
                    except json.JSONDecodeError:
                        continue
                prior = current.get(lesson['id'], {})
                lesson['revision'] = prior.get('revision', 0) + 1
                lesson['created_at'] = prior.get('created_at') or datetime.now(timezone.utc).isoformat()
                file.seek(0, os.SEEK_END)
                file.write(json.dumps(lesson, ensure_ascii=False, separators=(',', ':')) + '\n')
                file.flush()
                os.fsync(file.fileno())
            finally:
                fcntl.flock(file.fileno(), fcntl.LOCK_UN)
        return lesson

    def search(self, map_name='', side='', opponent='', phase='', topic='', limit=5):
        if type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError('limit must be between 1 and 10')
        query = {'map': map_name, 'side': side, 'opponent': opponent, 'phase': phase}
        query = {key: value.strip().casefold() for key, value in query.items() if value.strip()}
        topic = topic.strip().casefold()
        ranked = []
        for item in self.latest().values():
            if item['status'] not in ('hypothesis', 'supported'):
                continue
            conditions = item['conditions']
            if any(conditions.get(key, '').casefold() not in ('', 'any', value)
                   for key, value in query.items()):
                continue
            if topic and topic not in item['topics'] and topic not in item['lesson'].casefold():
                continue
            matches = sum(1 for key, value in query.items()
                          if conditions.get(key, '').casefold() == value)
            confidence = {'low': 0, 'medium': 1, 'high': 2}[item['confidence']]
            ranked.append((item['status'] == 'supported', matches, confidence, item['id'], item))
        ranked.sort(key=lambda row: row[:4], reverse=True)
        return [item for *_, item in ranked[:limit]]


def validate_evidence(journal_path, lesson):
    events = []
    with Path(journal_path).open(encoding='utf-8') as file:
        for line in file:
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    match_ids = {event.get('match_id') for event in events}
    for ref in lesson['evidence']:
        if ref['match_id'] not in match_ids:
            raise ValueError(f"evidence match_id not present in journal: {ref['match_id']}")
        candidates = [event for event in events if event.get('match_id') == ref['match_id']]
        if 'turn_id' in ref:
            candidates = [event for event in candidates if event.get('turn_id') == ref['turn_id']]
        if 'tick' in ref:
            candidates = [event for event in candidates if event.get('tick') == ref['tick']]
        if 'event' in ref:
            candidates = [event for event in candidates if event.get('event') == ref['event']]
        if not candidates:
            raise ValueError('evidence reference did not match a journal event: ' + json.dumps(ref))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', type=Path, default=DEFAULT_STORE)
    commands = parser.add_subparsers(dest='command', required=True)
    add = commands.add_parser('add', help='append a versioned lesson after checking its evidence')
    add.add_argument('--journal', type=Path, required=True)
    add.add_argument('--lesson-json', type=Path, required=True)
    search = commands.add_parser('search', help='find relevant non-retired lessons')
    search.add_argument('--map', default='')
    search.add_argument('--side', default='')
    search.add_argument('--opponent', default='')
    search.add_argument('--phase', default='')
    search.add_argument('--topic', default='')
    search.add_argument('--limit', type=int, default=5)
    args = parser.parse_args()
    store = ExperienceStore(args.store)
    try:
        if args.command == 'add':
            raw = json.loads(args.lesson_json.read_text(encoding='utf-8'))
            lesson = validate_lesson(raw)
            validate_evidence(args.journal, lesson)
            print(json.dumps(store.upsert(lesson), ensure_ascii=False, indent=2))
        else:
            print(json.dumps({'lessons': store.search(args.map, args.side, args.opponent,
                                                      args.phase, args.topic, args.limit)},
                             ensure_ascii=False, indent=2))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print('experience:', exc, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
