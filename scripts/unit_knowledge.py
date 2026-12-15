"""Translate Nanolathe catalogue flags and aggregate diagnostics into agent-facing facts."""
import copy

# Mirrors internal/aikit/info.go. Role is a bit set, not an enum.
ROLE_NAMES = ('commander', 'builder', 'factory', 'metal_extractor', 'energy_producer',
              'metal_maker', 'storage', 'radar', 'sonar', 'jammer', 'defense', 'combat',
              'air', 'naval', 'hover', 'amphibious', 'scout', 'anti_air', 'artillery',
              'transport', 'bomber', 'fighter', 'kamikaze', 'mobile', 'assist',
              'stockpile', 'interceptor', 'module', 'upgrade', 'gate')
FAIL_REASONS = (
    ('no_site', 'No valid footprint was found near the requested location.'),
    ('build_gate', 'The builder was not allowed to build at the selected site.'),
    ('queue_refused', 'The construction producer refused the request.'),
    ('no_actor', 'Every actor was unavailable or had changed.'),
    ('order_refused', 'The order was refused; the aggregate does not establish a specific cause.'),
    ('target_unavailable', 'The target was unavailable when the order was applied.'),
)
FAIL_KINDS = ('move', 'attack', 'attack_position', 'patrol', 'guard', 'repair', 'reclaim',
              'stop', 'build', 'produce', 'replace', 'unblock', 'clear', 'stockpile',
              'load', 'unload', 'activate', 'deactivate', 'cloak', 'decloak', 'breach')


def describe_unit(unit, key_field='type'):
    """Use only the catalogue fields already exposed for this own or visible unit."""
    role = unit.get('role')
    if type(role) is int and role >= 0:
        unit['roles'] = [name for i, name in enumerate(ROLE_NAMES) if role & (1 << i)]
        unknown = role & ~((1 << len(ROLE_NAMES)) - 1)
        if unknown:
            unit['unknown_role_bits'] = unknown
    return unit


def describe_result(result):
    if not isinstance(result, dict):
        return None
    summary = {'scope': 'previous batch aggregate; not per-order confirmation', 'reasons': []}
    reasons = result.get('reasons')
    if isinstance(reasons, list):
        for index, count in enumerate(reasons):
            if type(count) is int and count > 0:
                code, explanation = FAIL_REASONS[index] if index < len(FAIL_REASONS) else ('unknown', 'Unknown reason index.')
                summary['reasons'].append({'index': index, 'code': code, 'count': count, 'meaning': explanation})
    kinds = result.get('fail_kinds')
    if isinstance(kinds, list):
        summary['refused_kinds'] = [{'kind': FAIL_KINDS[i] if i < len(FAIL_KINDS) else 'unknown', 'count': count}
                                    for i, count in enumerate(kinds) if type(count) is int and count > 0]
    if result.get('Failed', 0) and not summary['reasons']:
        summary['note'] = 'Failed commands were reported without a mapped reason; cause is unknown.'
    return summary


def enrich_observation(observation):
    obs = copy.deepcopy(observation)
    for unit in obs.get('units', []):
        describe_unit(unit)
        for option in unit.get('build_options', []):
            describe_unit(option, 'key')
    for contact in obs.get('enemies', []):
        if contact.get('visible'):
            describe_unit(contact)
    obs['last_result_explained'] = describe_result(obs.get('last_result'))
    return obs
