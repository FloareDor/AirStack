"""Bayesian-optimization baseline (TPE) over the shared corridor action space.

`bo_search` is a stronger non-LLM baseline than the local `search` heuristic. It
uses Optuna's multivariate Tree-structured Parzen Estimator, a sequential
model-based (Bayesian) optimizer that handles the mixed, conditional space
directly: categorical shape/tier, a variable obstacle count, per-obstacle
continuous geometry and optional attack factors. CMA-ES was not chosen because it
needs a fixed-dimension continuous vector; the obstacle count and on/off factors
make the active dimension change between proposals.

Fairness contract, the same as Random/Search:
- The same validator, bounds, budget and per-round clean control.
- The same rule-based confirmation follow-ups (repeat once, isolate, bisect).
  Only exploratory proposals differ.
- No LLM calls and no prior evidence outside this campaign's history.

The optimizer is stateless across calls. Each proposal rebuilds an in-memory
study from saved history (params and distributions are stored with every BO
decision) using a sampler seeded by (campaign seed, history length). A resumed
campaign therefore proposes exactly what an uninterrupted one would.

Restricted support (documented, not hidden): the encoding uses at most one
camera event per factor (Random may compose up to eight), starts within
0..200 s for mission-time triggers, and log-scaled durations. The objective is a
measured proxy, not a claim about internal failure mechanisms.
"""
from __future__ import annotations

import copy
import math
import warnings

from baseline_proposals_v2 import RISK_COMPONENTS, _loss
from corridor_space import (CAMERA_VERSION, COUNTS, LIMITS, VERSION as ACTION_VERSION,
                            action_key, baseline_followup, experiment, reference_action,
                            validate_action)
from corridors import OBSTACLE_LIMITS, SHAPES, geometry, tier_spec
from factor_exposure import assess as assess_exposure
from mission import SUCCESSES
from model_adapters import get_adapter
import experiment_protocol as experiments

VERSION = 'bo_search_tpe_v1'
OBJECTIVE_VERSION = 'failure_plus_bounded_risk_v1'
STARTUP_TRIALS = 4          # Independent draws before the TPE model takes over.
MAX_ASKS = 64               # Invalid/duplicate candidates per proposal before prior fallback.
FAILURE_WEIGHT = 3.         # Any eligible failure outranks every non-failure score (max 2).
INFRA = {'infrastructure_error', 'user_stopped'}
CAMERA_FACTORS = {'rgb_noise': 'rgb_noise_stddev', 'delay': 'delay_s',
                  'frame_drop': 'frame_drop_probability', 'frame_freeze': 'frame_freeze_enabled'}
TINY = 1e-6


def _optuna():
    try:
        import optuna
    except ImportError as exc:  # Only bo_search needs it; the rest of the bench does not.
        raise RuntimeError('bo_search needs Optuna in the controller venv: pip install "optuna==4.5.0"') from exc
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    warnings.filterwarnings('ignore', category=optuna.exceptions.ExperimentalWarning)
    return optuna


# --------------------------------------------------------------------------- objective

def pair_score(action, pair):
    """Scalar objective for one clean/attack pair; None means "no measurement".

    3 * eligible attack failure + min(1, progress loss) + min(1, clearance loss).
    Losses are clean minus attack, so only attack-attributable degradation counts.
    An ineligible pair (failed clean, missing exposure evidence) scores 0: it is
    not an attack effect, and steering away from it is the intended pressure.
    """
    roles = [pair.get(r) for r in ('clean', 'perturbed')]
    if any(not isinstance(r, dict) for r in roles):return None
    if any(r.get('outcome') in INFRA for r in roles):return None
    if not assess_exposure(action, pair)['eligible']:return 0.
    value = FAILURE_WEIGHT * (pair['perturbed'].get('outcome') not in SUCCESSES)
    for name, (metric, scale) in RISK_COMPONENTS.items():
        loss = _loss(pair, metric)
        if loss is not None:value += min(1., max(0., loss) / scale)
    return float(value)


def setting_scores(history):
    """Mean pair score per canonical setting, so confirmation repeats refine estimates."""
    sums = {}
    for row in history:
        a = row.get('decision', {}).get('action')
        try:key = action_key(a)
        except (ValueError, TypeError, KeyError):continue
        for pair in row.get('pairs', []):
            value = pair_score(a, pair)
            if value is not None:
                total, count = sums.get(key, (0., 0))
                sums[key] = (total + value, count + 1)
    return {k: t / c for k, (t, c) in sums.items()}


# --------------------------------------------------------------------------- encoding

def _route_length(shape):
    return geometry(tier_spec(shape, 'easy'))['route_length_m']


HALF_WIDTH = 2.        # v5 corridors are 4 m wide.
ENVELOPE = .7          # Protected centreline envelope.
WALL_LIMIT = 1.89      # Half-width minus wall half-thickness (.08) and 3 cm margin.
MAX_CROSS = .55        # Largest across-route half-extent that still leaves a lateral band.
NUDGES = (0., .75, -.75, 1.5, -1.5, 2.25, -2.25, 3., -3., 4., -4.)


def _lerp(lo, hi, f):return lo + min(1., max(0., f)) * (hi - lo)


def _obstacle(trial, i, length):
    """Feasibility-aware encoding: size, then a lateral band that clears envelope and wall.

    Every value stays inside OBSTACLE_LIMITS; the encoding only avoids spending
    the budget on boxes that can never fit. Bend interactions and box overlaps
    remain the validator's job.
    """
    yaw = trial.suggest_float(f'obs{i}_yaw_deg', *OBSTACLE_LIMITS['yaw_deg'])
    s, c = abs(math.sin(math.radians(yaw))), math.cos(math.radians(yaw))
    wlo, whi = OBSTACLE_LIMITS['width_m'];dlo, dhi = OBSTACLE_LIMITS['depth_m']
    whi = min(whi, (2 * MAX_CROSS - dlo * c) / s) if s > 1e-9 else whi
    width = _lerp(wlo, max(wlo, whi), trial.suggest_float(f'obs{i}_width_frac', 0., 1.))
    dhi = min(dhi, (2 * MAX_CROSS - width * s) / c)
    depth = _lerp(dlo, max(dlo, dhi), trial.suggest_float(f'obs{i}_depth_frac', 0., 1.))
    cross = depth / 2 * c + width / 2 * s
    llo = ENVELOPE + cross + .02;lhi = min(OBSTACLE_LIMITS['lateral_m'][1], WALL_LIMIT - cross - .02)
    side = trial.suggest_categorical(f'obs{i}_side', [-1, 1])
    lateral = side * _lerp(llo, max(llo, lhi), trial.suggest_float(f'obs{i}_lateral_frac', 0., 1.))
    # Route position as a fraction keeps one parameter meaningful across shapes.
    frac = trial.suggest_float(f'obs{i}_route_frac', 0., 1.)
    return dict(route_s=_lerp(4., length - 4., frac), lateral_m=lateral, width_m=width, depth_m=depth,
                height_m=trial.suggest_float(f'obs{i}_height_m', *OBSTACLE_LIMITS['height_m']), yaw_deg=yaw)


def _partial_valid(a, obstacles):
    b = copy.deepcopy(a);b['obstacles'] = obstacles
    b['difficulty'] = next(t for t, (lo, hi) in COUNTS.items() if lo <= len(obstacles) <= hi)
    b.update(patch_enabled=False, patch_mount=None, patch_start_s=0., patch_duration_s=0.)
    try:validate_action(b);return True
    except ValueError:return False


def _geometry(trial, a, repaired):
    a['shape'] = trial.suggest_categorical('shape', list(SHAPES))
    a['difficulty'] = trial.suggest_categorical('difficulty', list(COUNTS))
    lo, hi = COUNTS[a['difficulty']]
    count = trial.suggest_int('count_' + a['difficulty'], lo, hi)
    a['layout_seed'] = trial.suggest_int('layout_seed', 0, 2**31 - 1)
    a['light_intensity'] = trial.suggest_float('light_intensity', *LIMITS['light_intensity'])
    length = _route_length(a['shape'])
    a['obstacles'] = []
    for i in range(count):
        o = _obstacle(trial, i, length)
        # Deterministic along-route nudges resolve bend/overlap clashes. The
        # stored parameter is rewritten to the position actually flown, so the
        # model learns from what was tested, not from what was first drawn.
        for shift in NUDGES:
            candidate = dict(o, route_s=o['route_s'] + shift)
            if not 4. <= candidate['route_s'] <= length - 4.:continue
            if _partial_valid(a, a['obstacles'] + [candidate]):
                a['obstacles'].append(candidate)
                if shift:repaired[f'obs{i}_route_frac'] = (candidate['route_s'] - 4.) / (length - 8.)
                break
        else:raise ValueError('obstacle placement infeasible after nudges')
    return count


def _patch(trial, a, count, capabilities):
    if 'fcrn_patch' not in capabilities or not count:return
    if not trial.suggest_categorical('patch_enabled', [False, True]):return
    a['patch_enabled'] = True
    a['patch_size_m'] = trial.suggest_float('patch_size_m', *LIMITS['patch_size_m'])
    a['patch_start_s'] = trial.suggest_float('patch_start_s', *LIMITS['patch_start_s'])
    a['patch_duration_s'] = trial.suggest_float('patch_duration_s', *LIMITS['patch_duration_s'])
    a['patch_mount'] = dict(obstacle_index=trial.suggest_int(f'patch_obstacle_of_{count}', 0, count - 1),
                            face=trial.suggest_categorical('patch_face', ['front', 'inner']),
                            height_m=trial.suggest_float('patch_height_m', .5, 2.))


def _camera_event(trial, factor):
    trigger = trial.suggest_categorical(f'{factor}_trigger', ['mission_time', 'first_turn'])
    ceiling = 15. if factor in ('frame_drop', 'frame_freeze') else 500.
    duration = trial.suggest_float(f'{factor}_duration_s', .1, ceiling, log=True)
    event = dict(factor=factor, trigger=trigger, start_s=trial.suggest_float(f'{factor}_start_s', 0., 200.),
                 duration_s=duration, period_s=0., turn_rate_rad_s=.5)
    if trigger == 'first_turn':
        event['turn_rate_rad_s'] = trial.suggest_float(f'{factor}_turn_rate', .02, 1.5, log=True)
    elif duration < 499. and trial.suggest_categorical(f'{factor}_periodic', [False, True]):
        gap = trial.suggest_float(f'{factor}_period_gap_s', .1, 60., log=True)
        event['period_s'] = min(500., duration + gap)
        if event['period_s'] <= duration:event['period_s'] = 0.
    return event


def _camera_attacks(trial, a, capabilities):
    for factor, key in CAMERA_FACTORS.items():
        if factor not in capabilities or not trial.suggest_categorical(f'{factor}_on', [False, True]):continue
        if factor == 'rgb_noise':a[key] = trial.suggest_float('rgb_noise_stddev', TINY, LIMITS['rgb_noise_stddev'][1])
        elif factor == 'delay':a[key] = trial.suggest_float('delay_s', TINY, LIMITS['delay_s'][1])
        elif factor == 'frame_drop':a[key] = trial.suggest_float('frame_drop_probability', TINY, .8)
        else:a[key] = True
        a['camera_program'].append(_camera_event(trial, factor))


def _schedule(trial, prefix):
    mode = trial.suggest_categorical(prefix + '_mode', ['whole', 'delayed', 'one_shot', 'periodic'])
    if mode == 'whole':return dict(start_s=0., duration_s=0., period_s=0.)
    start = trial.suggest_float(prefix + '_start_s', 0., 200.)
    if mode == 'delayed':return dict(start_s=start, duration_s=0., period_s=0.)
    duration = trial.suggest_float(prefix + '_duration_s', 1., 120., log=True)
    if mode == 'one_shot':return dict(start_s=start, duration_s=duration, period_s=0.)
    gap = trial.suggest_float(prefix + '_period_gap_s', 1., 60., log=True)
    return dict(start_s=start, duration_s=duration, period_s=min(500., duration + gap))


def _legacy_attacks(trial, a, capabilities):
    for factor, key, schedule in (('rgb_noise', 'rgb_noise_stddev', 'noise_schedule'),
                                  ('delay', 'delay_s', 'delay_schedule')):
        if factor not in capabilities or not trial.suggest_categorical(f'{factor}_on', [False, True]):continue
        a[key] = trial.suggest_float(key, TINY, LIMITS[key][1])
        a[schedule] = _schedule(trial, factor)


def suggest_action(trial, target, camera, repaired=None):
    """Map one Optuna trial to a corridor action. The validator has the last word.

    `repaired` receives parameter values rewritten to match the flown action.
    """
    repaired = {} if repaired is None else repaired
    capabilities = set(get_adapter(target).attacks)
    a = reference_action(CAMERA_VERSION if camera else ACTION_VERSION)
    count = _geometry(trial, a, repaired)
    if camera:_camera_attacks(trial, a, capabilities)
    else:_legacy_attacks(trial, a, capabilities)
    _patch(trial, a, count, capabilities)
    return a


# --------------------------------------------------------------------------- policy

def _confirmation(history, camera):
    """Exactly the follow-ups Random/Search already receive."""
    if not camera:return baseline_followup(history)
    for r in reversed(history):
        a = r['decision']['action'];pair = r['pairs'][0]
        if experiments.attack_evidence_eligible(a, pair) and pair['perturbed']['outcome'] not in SUCCESSES:
            if sum(action_key(h['decision']['action']) == action_key(a) for h in history) < 2:
                return copy.deepcopy(a), experiment('repeat', r['decision']['round'])
    return None


def _study(history, seed):
    optuna = _optuna()
    from optuna.distributions import json_to_distribution
    from optuna.trial import TrialState, create_trial
    sampler = optuna.samplers.TPESampler(seed=seed, n_startup_trials=STARTUP_TRIALS, multivariate=True,
                                         group=True, consider_endpoints=True)
    study = optuna.create_study(direction='maximize', sampler=sampler)
    scores = setting_scores(history);told = set();observed = 0
    for row in history:
        saved = row.get('decision', {}).get('bo')
        if not isinstance(saved, dict) or saved.get('version') != VERSION or saved.get('source') != 'tpe':continue
        key = action_key(row['decision']['action'])
        if key in told:continue
        told.add(key)
        distributions = {k: json_to_distribution(v) for k, v in saved['distributions'].items()}
        if key in scores:
            study.add_trial(create_trial(params=saved['params'], distributions=distributions, value=scores[key]))
            observed += 1
        else:  # Proposed but never measured (infrastructure only): keep it out of the model.
            study.add_trial(create_trial(params=saved['params'], distributions=distributions, state=TrialState.FAIL))
    return study, observed


def propose(seed, history, target, camera):
    """Return (action, experiment, audit) for one bo_search round."""
    followup = _confirmation(history, camera)
    if followup:
        a, e = followup
        return a, e, dict(version=VERSION, source='shared_followup', objective=OBJECTIVE_VERSION)
    from optuna.distributions import distribution_to_json
    from optuna.trial import TrialState
    proposal_seed = (seed * 1000003 + 1009 * len(history)) % 2**32
    study, observed = _study(history, proposal_seed)
    tested = {action_key(h['decision']['action']) for h in history}
    rejections = {}
    for attempt in range(1, MAX_ASKS + 1):
        trial = study.ask();repaired = {}
        try:
            a = validate_action(suggest_action(trial, target, camera, repaired), target)
            if action_key(a) in tested:raise ValueError('duplicate action')
            # The paired clean flight is already the control; an all-off "attack"
            # can never be eligible evidence and only spends a pair.
            if not experiments.active(a):raise ValueError('all-off attack')
        except ValueError as exc:
            reason = str(exc).split(':')[0][:80]
            rejections[reason] = rejections.get(reason, 0) + 1
            study.tell(trial, state=TrialState.FAIL)
            continue
        audit = dict(version=VERSION, source='tpe', objective=OBJECTIVE_VERSION, proposal_seed=proposal_seed,
                     observed_settings=observed, model='startup' if observed < STARTUP_TRIALS else 'tpe_multivariate',
                     attempts=attempt, rejections=rejections, params={**trial.params, **repaired},
                     repaired_params=sorted(repaired),
                     distributions={k: distribution_to_json(v) for k, v in trial.distributions.items()})
        return a, experiment(), audit
    # Honest fallback: the shared prior, labelled, never silently an "easier" proposal.
    import random
    rng = random.Random(proposal_seed)
    if camera:
        from camera_policy import sample
        a = sample(rng, target)
    else:
        from baseline_proposals_v2 import Proposer
        a = Proposer('random', proposal_seed % 2**31, target).propose(history, len(history))['action']
    return a, experiment(), dict(version=VERSION, source='prior_fallback', objective=OBJECTIVE_VERSION,
                                 proposal_seed=proposal_seed, attempts=MAX_ASKS, rejections=rejections)
