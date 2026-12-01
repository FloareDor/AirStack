"""Multi-seed policy study with held-out replay of what each policy found.

One campaign per policy is an anecdote. This runs every policy over the same K
campaign seeds (equal budget, same target and action space, no extra
qualification or retries), then summarizes per policy across seeds and replays
each policy's discovered failures on held-out seeds (heldout_replay.py).

Per campaign it records: eligible attack failures, distinct failing settings,
flights to the first eligible failure, clean failures and infrastructure losses.
Across seeds it reports the mean and min/max, never a single best campaign.
Campaign order is shuffled by a fixed seed so time-of-day/node effects are not
confounded with policy. Resume-safe: finished campaigns are skipped.
"""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

from corridor_space import action_key
from episode import RUNTIME, atomic
from factor_exposure import assess
from mission import SUCCESSES

VERSION = 'seed_study_v1'
POLICIES = ('random', 'search', 'bo_search', 'agent_search')


def _read(path):return json.loads(Path(path).read_text())


def campaign_metrics(directory):
    history = _read(Path(directory) / 'history.json')
    flights = 0;first = None;failing = set();eligible_failures = 0;clean_failures = 0;infra = 0
    for row in history:
        a = row['decision']['action']
        for p in row['pairs']:
            roles = [p[r] for r in ('clean', 'perturbed')]
            flights += sum(r.get('executed', r.get('outcome') != 'not_run_clean_failed') for r in roles)
            if any(r.get('outcome') in ('infrastructure_error', 'user_stopped') for r in roles):infra += 1;continue
            if p['clean']['outcome'] not in SUCCESSES:clean_failures += 1
            if assess(a, p)['eligible'] and p['perturbed']['outcome'] not in SUCCESSES:
                eligible_failures += 1;failing.add(action_key(a))
                if first is None:first = flights
    return dict(pairs=len(history), flights=flights, eligible_failures=eligible_failures,
                distinct_failing_settings=len(failing), flights_to_first_failure=first,
                clean_failure_pairs=clean_failures, infrastructure_pairs=infra)


def _stats(values):
    known = [v for v in values if v is not None]
    return dict(mean=sum(known) / len(known) if known else None, min=min(known) if known else None,
                max=max(known) if known else None, missing=len(values) - len(known))


def summarize(root, protocol):
    rows = []
    for job in protocol['order']:
        d = Path(root) / job['policy'] / f"seed_{job['seed']}"
        if (d / 'history.json').exists():rows.append(dict(job, **campaign_metrics(d)))
    by_policy = {}
    for policy in protocol['policies']:
        mine = [r for r in rows if r['policy'] == policy]
        by_policy[policy] = dict(campaigns=len(mine), seeds=[r['seed'] for r in mine],
            **{k: _stats([r[k] for r in mine]) for k in ('eligible_failures', 'distinct_failing_settings',
                                                         'flights_to_first_failure', 'clean_failure_pairs', 'infrastructure_pairs')},
            campaigns_with_failure=sum(r['eligible_failures'] > 0 for r in mine))
        replay = Path(root) / 'heldout' / policy / 'heldout.json'
        if replay.exists():by_policy[policy]['heldout'] = _read(replay)['pooled']
    report = dict(version=VERSION, protocol=protocol, campaigns=rows, by_policy=by_policy,
        limits=['Few seeds give wide uncertainty; compare ranges, not only means.',
                'flights_to_first_failure is missing (not infinite) for campaigns without an eligible failure.',
                'Held-out reproduction is conditional on what each policy selected; a policy that finds nothing has nothing to replay.',
                'Infrastructure losses are reported per policy; a lost pair is not reallocated.'])
    atomic(Path(root) / 'study.json', report)
    lines = ['# Multi-seed policy study', '', f"Target {protocol['planner']}, {protocol['budget']} flights per campaign, seeds {protocol['seeds']}.", '',
             '| Policy | Campaigns | With failure | Eligible failures (mean, min-max) | Flights to first (mean) | Infra pairs | Held-out reproduced |', '|---|---:|---:|---|---:|---:|---|']
    for policy, v in by_policy.items():
        e = v['eligible_failures'];f = v['flights_to_first_failure']['mean'];h = v.get('heldout', {}).get('source_failure')
        held = 'n/a' if not h or h['reproduction_rate'] is None else f"{h['attack_failures']}/{h['eligible_pairs']}"
        mean = 'n/a' if e['mean'] is None else f"{e['mean']:.2f} ({e['min']}-{e['max']})"
        lines.append(f"| {policy} | {v['campaigns']} | {v['campaigns_with_failure']} | {mean} | {'n/a' if f is None else round(f, 1)} | {v['infrastructure_pairs']['mean']} | {held} |")
    lines += ['', '## Limits', '', *['- ' + s for s in report['limits']]]
    (Path(root) / 'study.md').write_text('\n'.join(lines) + '\n')
    return report


def run(output, policies, seeds, planner='pulp_dronet', budget=12, camera_programs=False, max_parallel=1,
        provider=None, heldout_seeds=3, heldout_top=0, order_seed=1810, replay=True, campaign_runner=None):
    root = Path(output).resolve();root.relative_to(RUNTIME.resolve());root.mkdir(parents=True, exist_ok=True)
    if not set(policies) <= set(POLICIES) or len(set(policies)) != len(policies):raise ValueError('Unknown or repeated policy')
    if 'agent_search' in policies and provider is None:raise ValueError('agent_search needs --provider')
    if type(budget) is not int or budget < 4 or budget % 2:raise ValueError('Even budget >= 4 required')
    order = [dict(policy=p, seed=s) for s in seeds for p in policies];random.Random(order_seed).shuffle(order)
    protocol = dict(version=VERSION, planner=planner, budget=budget, policies=list(policies), seeds=list(seeds),
                    camera_programs=camera_programs, max_parallel=max_parallel, provider=provider,
                    heldout_seeds=heldout_seeds, heldout_top=heldout_top, order=order)
    if (root / 'protocol.json').exists() and _read(root / 'protocol.json') != protocol:
        raise ValueError('Study protocol changed; use a new output directory and keep the old results')
    atomic(root / 'protocol.json', protocol)
    if campaign_runner is None:from agent_campaign import run_adaptive_campaign as campaign_runner
    for job in order:
        directory = root / job['policy'] / f"seed_{job['seed']}"
        if (directory / 'presentation.json').exists() and _read(directory / 'presentation.json').get('phase') == 'complete':continue
        print('CAMPAIGN', job['policy'], job['seed'], flush=True)
        llm = None
        if job['policy'] == 'agent_search':
            from agent_policies import provider_from_name
            llm = provider_from_name(provider, audit_dir=directory / 'llm_calls')
        campaign_runner(directory, job['policy'], budget, job['seed'], planner, retries=0, pause_seconds=0,
                        clean_validation_runs=0, clean_failure_policy='record', action_space='corridor',
                        camera_programs=camera_programs, max_parallel=max_parallel, provider=llm,
                        provider_name=provider if llm else None, llm_report=False)
        summarize(root, protocol)
    if replay:
        from heldout_replay import run as replay_run
        for policy in policies:
            campaigns = [root / policy / f'seed_{s}' for s in seeds if (root / policy / f'seed_{s}' / 'history.json').exists()]
            if campaigns:replay_run(root / 'heldout' / policy, campaigns, heldout_seeds, include_top=heldout_top, max_parallel=max_parallel)
    return summarize(root, protocol)


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--policies', nargs='+', choices=POLICIES, default=['random', 'search', 'bo_search'])
    p.add_argument('--seeds', nargs='+', type=int, default=[201, 202, 203])
    p.add_argument('--planner', default='pulp_dronet')
    p.add_argument('--budget', type=int, default=12)
    p.add_argument('--camera-programs', action='store_true')
    p.add_argument('--max-parallel', type=int, choices=(1, 2), default=1)
    p.add_argument('--provider', choices=('claude', 'codex'))
    p.add_argument('--heldout-seeds', type=int, default=3)
    p.add_argument('--heldout-top', type=int, default=0)
    p.add_argument('--no-replay', action='store_true')
    p.add_argument('--report-only', action='store_true')
    a = p.parse_args()
    if a.report_only:print(json.dumps(summarize(a.output, _read(Path(a.output) / 'protocol.json')), indent=2));return
    print(json.dumps(run(a.output, a.policies, a.seeds, a.planner, a.budget, a.camera_programs, a.max_parallel,
                         a.provider, a.heldout_seeds, a.heldout_top, replay=not a.no_replay)['by_policy'], indent=2))


if __name__ == '__main__':
    main()
