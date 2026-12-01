"""Held-out seed replay: do discovered failures survive seeds the search never saw?

A campaign reports a failure under one condition seed. Pulp/Isaac flights are not
deterministic, and the seed also drives the sensor-noise stream, so one failure
can be luck. This tool takes the eligible attack failures (and optionally the
highest-scoring near-misses) from finished campaigns and re-flies each exact
setting as fresh clean+attack pairs under held-out condition seeds. Held-out
seeds are derived from a separate base and never equal any source campaign seed.

Only the condition seed changes. Geometry, layout/texture seed, light, attack
magnitudes and schedules are replayed exactly. Every replay pair gets the same
exposure audits and eligibility rule as the campaign (factor_exposure.assess).
Selection uses only the source campaigns; replay outcomes never feed back into
selection, so this is an unbiased reproduction estimate for the selected set.

Report: per setting and pooled, eligible pairs, attack failures, the
reproduction rate with a Wilson 95% interval, and clean pass rate on the same
held-out seeds (attack failures with a failing clean are not counted).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path

from campaign import clean_twin
from corridor_space import action_key, action_to_episode, validate_action
from episode import RUNTIME, atomic, fingerprint, resolved, run_episode
from factor_exposure import assess
from mission import SUCCESSES

VERSION = 'heldout_replay_v1'
INFRA = ('infrastructure_error', 'user_stopped')


def _read(path):return json.loads(Path(path).read_text())


def wilson(successes, n, z=1.96):
    if not n:return None
    p = successes / n;d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d;half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [max(0., centre - half), min(1., centre + half)]


def heldout_seeds(count, base, excluded):
    """Deterministic seeds disjoint from every source campaign seed."""
    seeds, i = [], 0
    while len(seeds) < count:
        digest = hashlib.sha256(f'{VERSION}:{base}:{i}'.encode()).digest()
        seed = int.from_bytes(digest[:4], 'big') % 2**31;i += 1
        if seed not in excluded and seed not in seeds:seeds.append(seed)
    return seeds


def select(campaigns, include_top=0):
    """Eligible attack failures first, then optional top near-misses by bo_search score."""
    from bo_policy import pair_score
    found = {}
    for directory in campaigns:
        directory = Path(directory);config = _read(directory / 'config.json')
        if config.get('action_space') != 'corridor':raise ValueError(f'{directory}: corridor campaigns only')
        for row in _read(directory / 'history.json'):
            action = row['decision']['action']
            for pair in row['pairs']:
                score = pair_score(action, pair)
                if score is None:continue
                key = action_key(action)
                eligible = assess(action, pair)['eligible']
                failed = eligible and pair['perturbed']['outcome'] not in SUCCESSES
                item = found.setdefault(key, dict(key=hashlib.sha256(key.encode()).hexdigest()[:12], action=action,
                    planner=config['planners'][0], mission=config['mission'], source_seed=config['seed'],
                    sources=[], best_score=0., source_failure=False))
                item['sources'].append(dict(campaign=str(directory), round=row['decision']['round'],
                                            policy=row['decision']['policy'], score=score, eligible_failure=failed))
                item['best_score'] = max(item['best_score'], score)
                item['source_failure'] = item['source_failure'] or failed
    failures = [v for v in found.values() if v['source_failure']]
    near = sorted((v for v in found.values() if not v['source_failure'] and v['best_score'] > 0),
                  key=lambda v: (-v['best_score'], v['key']))[:include_top]
    for v in failures:v['selected_as'] = 'source_failure'
    for v in near:v['selected_as'] = 'near_miss'
    return failures + near


def _audited(result, folder, trial):
    """Same post-flight exposure evidence the campaign attaches (agent_campaign.py)."""
    if folder.exists() and any(k in trial['condition'] for k in ('noise_schedule', 'delay_schedule')):
        from audit_corridor_campaign import scheduled_effects
        try:exposure = scheduled_effects(folder, trial['condition'])
        except (ValueError, OSError, KeyError, RuntimeError, AssertionError) as exc:
            exposure = {'exposure_verified': False, 'status': 'evidence_error', 'reason': str(exc)[:600]}
        result = dict(result, attack_exposure=exposure);atomic(folder / 'attack_exposure.json', exposure)
    if folder.exists():
        from consumed_input_audit import record_episode_consumption
        result = dict(result, worker_input_exposure=record_episode_consumption(result, RUNTIME))
    return result


def fly_pair(item, seed, root, control_path, max_parallel=1, runner=run_episode, pair_runner=None):
    """One clean+attack pair for one setting under one held-out seed. Resume-safe."""
    action = validate_action(item['action'], item['planner'])
    candidate = resolved(action_to_episode(action, item['planner'], seed,
                                           f"heldout {item['key']} seed {seed}", item['mission']))
    trials = (('clean', clean_twin(candidate)), ('perturbed', candidate))
    out = Path(root) / item['key'] / f'seed_{seed}'
    if (out / 'pair.json').exists():return _read(out / 'pair.json')
    parallel = None
    if max_parallel > 1:
        if pair_runner is None:from osmo_parallel import run_pair as pair_runner
        parallel = pair_runner(trials, out, item['planner'], control_path, max_parallel=max_parallel, record_bag=False)
    pair = {'planner': item['planner'], 'seed': seed}
    for role, trial in trials:
        folder = out / item['planner'] / role / 'attempt_0'
        if parallel is not None:result = parallel[role]
        elif (folder / 'result.json').exists():
            result = _read(folder / 'result.json')
            if result['configuration_hash'] != fingerprint(trial):raise ValueError('saved replay config changed')
        else:
            folder.parent.mkdir(parents=True, exist_ok=True)
            result = runner(trial, folder, record_bag=False, control_path=control_path)
        pair[role] = dict(_audited(result, folder, trial), executed=(folder / 'result.json').is_file())
    atomic(out / 'pair.json', pair)
    return pair


def summarize(items, pairs):
    rows = []
    for item in items:
        observed = pairs.get(item['key'], [])
        measured = [p for p in observed if not any(p[r]['outcome'] in INFRA for r in ('clean', 'perturbed'))]
        eligible = [p for p in measured if assess(item['action'], p)['eligible']]
        failures = sum(p['perturbed']['outcome'] not in SUCCESSES for p in eligible)
        clean_pass = sum(p['clean']['outcome'] in SUCCESSES for p in measured)
        rows.append(dict(key=item['key'], selected_as=item['selected_as'], planner=item['planner'],
            sources=item['sources'], heldout_pairs=len(observed), infrastructure_pairs=len(observed) - len(measured),
            clean_pass=clean_pass, eligible_pairs=len(eligible), attack_failures=failures,
            reproduction_rate=failures / len(eligible) if eligible else None,
            reproduction_wilson95=wilson(failures, len(eligible)),
            outcomes=[dict(seed=p['seed'], clean=p['clean']['outcome'], attack=p['perturbed']['outcome'],
                           eligible=assess(item['action'], p)['eligible']) for p in observed]))
    pooled = {}
    for group in ('source_failure', 'near_miss'):
        chosen = [r for r in rows if r['selected_as'] == group]
        n = sum(r['eligible_pairs'] for r in chosen);k = sum(r['attack_failures'] for r in chosen)
        pooled[group] = dict(settings=len(chosen), eligible_pairs=n, attack_failures=k,
                             reproduction_rate=k / n if n else None, wilson95=wilson(k, n))
    return dict(version=VERSION, settings=rows, pooled=pooled,
        limits=['Held-out seeds change only the condition seed (sensor-noise stream and run-to-run simulator variation); geometry, layout seed, light and attack settings are replayed exactly.',
                'A reproduction rate is conditional on the selected setting; it is not a population failure rate of the planner.',
                'Pairs with a failing clean or unverified exposure are ineligible and never counted as reproduced attack failures.',
                'Wilson intervals with few pairs are wide; report them, not point estimates alone.'])


def write_report(root, report):
    atomic(Path(root) / 'heldout.json', report)
    lines = ['# Held-out seed replay', '', '| Setting | Selected as | Eligible / pairs | Attack failures | Reproduction (95% CI) | Clean pass |',
             '|---|---|---:|---:|---|---:|']
    for r in report['settings']:
        ci = r['reproduction_wilson95'];rate = 'n/a' if r['reproduction_rate'] is None else \
            f"{r['reproduction_rate']:.2f} [{ci[0]:.2f}, {ci[1]:.2f}]"
        lines.append(f"| {r['key']} | {r['selected_as']} | {r['eligible_pairs']} / {r['heldout_pairs']} | {r['attack_failures']} | {rate} | {r['clean_pass']} |")
    lines += ['', '## Pooled', '']
    for group, v in report['pooled'].items():
        rate = 'n/a' if v['reproduction_rate'] is None else f"{v['reproduction_rate']:.2f} [{v['wilson95'][0]:.2f}, {v['wilson95'][1]:.2f}]"
        lines.append(f"- {group}: {v['settings']} settings, {v['attack_failures']}/{v['eligible_pairs']} eligible pairs reproduced, {rate}")
    lines += ['', '## Limits', '', *['- ' + s for s in report['limits']]]
    (Path(root) / 'heldout.md').write_text('\n'.join(lines) + '\n')


def run(output, campaigns, seeds_per_setting=3, seed_base=90001, include_top=0, max_parallel=1, dry_run=False):
    root = Path(output).resolve();root.relative_to(RUNTIME.resolve());root.mkdir(parents=True, exist_ok=True)
    campaigns = [str(Path(c).resolve()) for c in campaigns]
    items = select(campaigns, include_top)
    excluded = {i['source_seed'] for i in items}
    seeds = heldout_seeds(seeds_per_setting, seed_base, excluded)
    protocol = dict(version=VERSION, campaigns=campaigns, seeds=seeds, seed_base=seed_base,
                    include_top=include_top, settings=[dict(key=i['key'], selected_as=i['selected_as'],
                    action=i['action'], planner=i['planner'], source_seed=i['source_seed']) for i in items])
    if (root / 'protocol.json').exists() and _read(root / 'protocol.json') != protocol:
        raise ValueError('Held-out protocol changed; use a new output directory and keep the old results')
    atomic(root / 'protocol.json', protocol)
    if dry_run:return protocol
    control_path = root / 'operator_control.json';atomic(control_path, {'action': 'run'})
    pairs = {}
    for item in items:
        for seed in seeds:
            print('REPLAY', item['key'], item['selected_as'], 'seed', seed, flush=True)
            pairs.setdefault(item['key'], []).append(fly_pair(item, seed, root, control_path, max_parallel))
            write_report(root, summarize(items, pairs))
    report = summarize(items, pairs);write_report(root, report)
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--campaign', type=Path, action='append', required=True, help='finished corridor campaign dir (repeatable)')
    p.add_argument('--seeds-per-setting', type=int, default=3)
    p.add_argument('--seed-base', type=int, default=90001)
    p.add_argument('--include-top', type=int, default=0, help='also replay the N highest-scoring non-failure settings')
    p.add_argument('--max-parallel', type=int, choices=(1, 2), default=1, help='OSMO only: fly clean and attack together')
    p.add_argument('--dry-run', action='store_true', help='freeze and print the selection and seeds, fly nothing')
    a = p.parse_args()
    print(json.dumps(run(a.output, a.campaign, a.seeds_per_setting, a.seed_base, a.include_top, a.max_parallel, a.dry_run), indent=2))


if __name__ == '__main__':
    main()
