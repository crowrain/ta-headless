#!/usr/bin/env python3
"""Run one persisted DSH session against a running TA MCP match."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

PROMPT = '''You command one turn of a Total Annihilation match. Use only mcp__ta__ tools.
Call get_observation, read_match_memory, and get_recent_events at the start of every turn.
At the opening of a match, call get_strategy_guidance(topic='opening'). Before a material
strategy change, request the relevant economy, build, scouting or combat topic. These are
source-linked notes about original TA 3.1c, not guaranteed Nanolathe behavior. Check their
caveats, then use the live observation, active catalogue, build_options and bridge validation
to decide what is available and true in this match. Do not copy reference stats into orders.
At the start of a match and before a major strategy change, call search_experience with a short
topic such as scouting, economy or attack. Past-match notes are hypotheses with evidence links,
not facts about the current opponent or current game. Use them only when their conditions fit,
and preserve their uncertainty in your plan.
Event status identifies observed changes, visibility changes, aggregate results or heuristics;
model hypotheses are not verified observations. Use the exact
match_id, turn_id, observation_id in all calls. Memory contact_history records past
observations; only the current observation establishes visibility for attack.
Choose at most one action per completed own unit, using exact build_options and current
visible targets. Commands are objects with these fields:
{"kind":"build","actor":number,"product":"unit key","x":number,"z":number,"spot":number}
{"kind":"produce","actor":number,"product":"unit key","count":number}
{"kind":"move","actor":number,"x":number,"z":number}
{"kind":"attack","actor":number,"target":number}
Use a listed spot index for an extractor; use -1 for other buildings. Prioritise an
extractor, energy, a factory, scouting and visible enemies. Do not interrupt a builder
with a build order. An empty array is valid. Call submit_orders with commands and a
request_id unique to this turn. Read its decisions. Before finishing, use update_match_memory
with the current memory version to maintain the objective, short plan, tasks and hypotheses.
Unit roles are bit flags; use decoded roles, names, descriptions and get_unit_info instead of
guessing from numbers or abbreviations. Build costs are total costs, not necessarily a minimum
storage capacity. metal_maker converts energy to metal; it is not a unit factory.
Use air_dps to choose a unit able to attack a visible air target; zero means no catalogued
anti-air damage. An attack requires current direct visibility. A queued order may fail later.
last_result_explained describes the previous batch in aggregate, not a particular order or
an exact cause. Do not infer range, destruction, obstruction, or failure reason without evidence.
No visible contacts does not mean the map is clear. If no contacts for 3 turns, give a scout
or combat unit an exploration waypoint to a different plausible start or unexplored area;
maintain a few defenders. If a substantial force is idle, send part toward a scouting objective
instead of indefinitely building more factories. Use sampled move events to assess progress;
one distant or unchanged position does not prove a path is blocked. Factory build orders do
not reveal production progress: use resources, queues and observations, avoid unproven claims.
Treat known_events as unverified agent reports; derive facts from observations and events.
Put uncertain explanations, including non-enemy ones, in hypotheses; enemy guesses in
enemy_hypotheses. Revisit and correct hypotheses as evidence changes.
For each known_events, hypotheses or enemy_hypotheses entry, send only {"tick": number, "text": "note"}.
Keep each note within 300 characters. Do not send source or status: the bridge adds them.
The tick cannot exceed the current tick.
Send only memory fields you want to change; each array replaces its previous contents.
If rejected, read the error, correct the request and retry with the current memory version.
Then call finish_turn. Stop after finishing exactly this turn. A queued
command is not proof of execution; inspect last_result on the next turn.
'''


def save_state(path, state):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as file:
        json.dump(state, file, ensure_ascii=False)
        file.write('\n')
    os.replace(temp, path)


async def main(args):
    token_path = args.token_file.expanduser()
    if token_path.stat().st_mode & 0o077:
        raise ValueError('token file must not be accessible to group or others')
    token = token_path.read_text(encoding='utf-8').strip()
    state_path = args.state_file.expanduser()
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    log_path = args.event_log.expanduser()
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    environment = dict(os.environ, TA_MCP_TOKEN=token)
    async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + token}, timeout=30) as http:
        async with streamable_http_client(args.url, http_client=http) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                async def call(name, arguments=None):
                    result = await client.call_tool(name, arguments or {})
                    if result.isError:
                        raise RuntimeError(str(result.content))
                    return result.structuredContent or json.loads(result.content[0].text)
                with os.fdopen(fd, 'a', encoding='utf-8', buffering=1) as log:
                    while True:
                        observation = await call('get_observation')
                        match_id = observation['match_id']
                        if state.get('match_id') and state['match_id'] != match_id:
                            raise RuntimeError('state file belongs to a different match')
                        state['match_id'] = match_id
                        save_state(state_path, state)
                        status = observation['state']
                        if status in ('completed', 'failed', 'stopped'):
                            print('match', match_id, status, flush=True)
                            return 0 if status == 'completed' else 1
                        if status != 'waiting_for_agent':
                            await asyncio.sleep(0.5)
                            continue
                        ids = {key: observation[key] for key in ('match_id', 'turn_id', 'observation_id')}
                        try:
                            operator = await call('take_operator_instructions', ids)
                        except RuntimeError:
                            # A manual order may have closed this turn while it was being read.
                            await asyncio.sleep(0.2)
                            continue
                        instructions = operator.get('instructions', [])
                        turn_prompt = PROMPT
                        if instructions:
                            turn_prompt += ('\nOperator instructions for this turn (apply if possible; '
                                            'explain any conflict or inability in your final summary):\n' +
                                            json.dumps(instructions, ensure_ascii=False) + '\n')
                        command = [args.dsh_path, '--profile', args.profile, '--patch', str(args.patch.expanduser()),
                                   '--permission-mode', 'read-only', '--approval-policy', 'never', '--json']
                        if state.get('session_id'):
                            command += ['--session-id', state['session_id']]
                        command += ['-']
                        print('match', match_id, 'turn', ids['turn_id'], flush=True)
                        log.write(json.dumps({'type': 'turn_start', **ids, 'time': time.time()}) + '\n')
                        proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=environment)
                        proc.stdin.write(turn_prompt.encode())
                        await proc.stdin.drain()
                        proc.stdin.close()
                        if instructions:
                            try:
                                await call('acknowledge_operator_instructions', {'match_id':match_id,
                                    'turn_id':ids['turn_id'], 'instruction_ids':[item['id'] for item in instructions]})
                            except RuntimeError as exc:
                                log.write(json.dumps({'type':'instruction_ack_error', **ids, 'error':str(exc)}) + '\n')

                        summaries = []
                        async def read_events():
                            async for line in proc.stdout:
                                try:
                                    event = json.loads(line)
                                except ValueError:
                                    event = {'type': 'unparsed', 'text': line.decode(errors='replace')}
                                if event.get('type') == 'session' and event.get('sessionId'):
                                    session_id = event['sessionId']
                                    if state.get('session_id') and state['session_id'] != session_id:
                                        raise RuntimeError('DSH returned an unexpected session id')
                                    state['session_id'] = session_id
                                    save_state(state_path, state)
                                if event.get('type') == 'final' and isinstance(event.get('text'), str) and event['text'].strip():
                                    summaries.append(event['text'][:12000])
                                log.write(json.dumps({'type': 'dsh_event', **ids, 'event': event}, ensure_ascii=False) + '\n')

                        async def read_diagnostics():
                            async for line in proc.stderr:
                                log.write(json.dumps({'type': 'dsh_stderr', **ids,
                                    'text': line.decode(errors='replace')}, ensure_ascii=False) + '\n')

                        readers = [asyncio.create_task(read_events()), asyncio.create_task(read_diagnostics())]
                        try:
                            try:
                                await asyncio.wait_for(proc.wait(), args.timeout)
                                error = '' if proc.returncode == 0 else f'DSH exit {proc.returncode}'
                            except asyncio.TimeoutError:
                                proc.kill()
                                await proc.wait()
                                error = 'DSH timeout'
                            await asyncio.gather(*readers)
                        finally:
                            if proc.returncode is None:
                                proc.kill()
                                await proc.wait()
                            for reader in readers:
                                if not reader.done():
                                    reader.cancel()
                        if summaries:
                            await call('record_agent_summary', {**ids, 'text': summaries[-1]})
                        current = await call('get_observation')
                        if current.get('state') == 'waiting_for_agent' and all(current.get(k) == v for k, v in ids.items()):
                            result = await call('finish_turn', {**ids, 'discard_orders': True})
                            log.write(json.dumps({'type': 'fallback', **ids, 'error': error or 'DSH did not finish turn',
                                                  'result': result}, ensure_ascii=False) + '\n')
                        elif error:
                            log.write(json.dumps({'type': 'dsh_error', **ids, 'error': error}, ensure_ascii=False) + '\n')
                        # Give the arena a chance to publish the next observation.
                        await asyncio.sleep(0.2)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:18792/mcp')
    parser.add_argument('--token-file', required=True, type=Path)
    parser.add_argument('--dsh-path', default='dsh')
    parser.add_argument('--profile', default='ta-commander')
    parser.add_argument('--patch', required=True, type=Path)
    parser.add_argument('--state-file', required=True, type=Path)
    parser.add_argument('--event-log', required=True, type=Path)
    parser.add_argument('--timeout', type=float, default=210)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error('timeout must be positive')
    try:
        sys.exit(asyncio.run(main(args)))
    except (OSError, ValueError, RuntimeError) as exc:
        print('commander:', exc, file=sys.stderr)
        sys.exit(1)
