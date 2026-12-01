import copy
import random

import pytest

pytest.importorskip('optuna')
import bo_policy
from corridor_space import CorridorPolicy, action_key, experiment, validate_action


def row(decision, clean='route_completed', attack='route_completed', progress=100., clearance=.5):
    return dict(decision=decision, pairs=[dict(
        clean=dict(outcome=clean, metrics=dict(route_progress_percent=100., minimum_obstacle_clearance_m=.5)),
        perturbed=dict(outcome=attack, metrics=dict(route_progress_percent=progress, minimum_obstacle_clearance_m=clearance)))])


def policy(target, camera, seed=7):
    p = CorridorPolicy('bo_search', seed)
    p.campaign_context = dict(target_planner=target, camera_programs=camera)
    return p


def campaign(target, camera, rounds, outcome=lambda a: ('route_completed', 100., .5), seed=7):
    p = policy(target, camera, seed);history = []
    for _ in range(rounds):
        d = p.choose_next(history, rounds - len(history))
        attack, progress, clearance = outcome(d['action'])
        history.append(row(d, attack=attack, progress=progress, clearance=clearance))
    return history


@pytest.mark.parametrize('target,camera', [('pulp_dronet', True), ('kim', True), ('mononav', False), ('kim', False)])
def test_proposals_valid_distinct_and_target_safe(target, camera):
    history = campaign(target, camera, 8)
    keys = [action_key(r['decision']['action']) for r in history]
    assert len(set(keys)) == len(keys)
    for r in history:
        a = r['decision']['action']
        assert validate_action(a, target) == a
        assert r['decision']['policy'] == 'bo_search' and r['decision']['bo']['version'] == bo_policy.VERSION
        if target != 'kim':assert not a['patch_enabled']
        assert bo_policy.experiments.active(a)  # never an all-off attack twin
    assert sum(r['decision']['bo']['source'] == 'tpe' for r in history) >= 7  # fallback is rare


def test_resume_reproduces_uninterrupted_campaign():
    full = campaign('pulp_dronet', True, 6)
    resumed = full[:3]
    p = policy('pulp_dronet', True)
    for _ in range(3):
        d = p.choose_next(copy.deepcopy(resumed), 6 - len(resumed))
        resumed.append(row(d))
    assert [r['decision']['action'] for r in resumed] == [r['decision']['action'] for r in full]


def test_seed_changes_proposals():
    a = campaign('pulp_dronet', True, 3, seed=1);b = campaign('pulp_dronet', True, 3, seed=2)
    assert [r['decision']['action'] for r in a] != [r['decision']['action'] for r in b]


def test_shared_confirmation_follow_up(monkeypatch):
    monkeypatch.setattr(bo_policy.experiments, 'attack_evidence_eligible', lambda a, p: True)
    first = campaign('pulp_dronet', True, 1)
    failed = [row(first[0]['decision'], attack='collision', progress=40.)]
    d = policy('pulp_dronet', True).choose_next(failed, 5)
    assert d['bo']['source'] == 'shared_followup' and d['experiment']['kind'] == 'repeat'
    assert action_key(d['action']) == action_key(first[0]['decision']['action'])


def test_pair_score_orders_failure_above_any_degradation(monkeypatch):
    monkeypatch.setattr(bo_policy, 'assess_exposure', lambda a, p: dict(eligible=True))
    score = lambda **k: bo_policy.pair_score({}, row({}, **k)['pairs'][0])
    assert score() == 0.
    assert score(progress=50., clearance=.1) == pytest.approx(.5 + 1.)  # clearance loss .4/.25 caps at 1
    assert score(attack='collision', progress=100.) == pytest.approx(3.)
    assert score(attack='collision') > score(progress=0., clearance=0.)
    assert score(attack='infrastructure_error') is None
    monkeypatch.setattr(bo_policy, 'assess_exposure', lambda a, p: dict(eligible=False))
    assert score(attack='collision') == 0.  # Failed clean / unverified exposure is never an attack effect.


def test_tpe_concentrates_on_synthetic_failure_region(monkeypatch):
    """Sanity check of the optimizer loop, not evidence about real flights."""
    monkeypatch.setattr(bo_policy, 'assess_exposure', lambda a, p: dict(eligible=True))
    monkeypatch.setattr(bo_policy, '_confirmation', lambda h, c: None)
    def synthetic(a):
        noise = a['rgb_noise_stddev'] / 32.;crowd = len(a['obstacles']) / 7.
        return ('collision', 100., .5) if noise > .6 and crowd > .5 else ('route_completed', 100. - 60 * noise * crowd, .5)
    history = campaign('mononav', False, 24, synthetic)
    late = [bo_policy.pair_score(r['decision']['action'], r['pairs'][0]) for r in history[12:]]
    rng = random.Random(0)
    from camera_policy import sample  # Shared prior, the Random baseline's distribution.
    prior = [synthetic(sample(rng, 'mononav')) for _ in range(200)]
    prior_rate = sum(o[0] == 'collision' for o in prior) / len(prior)
    tpe_rate = sum(v >= bo_policy.FAILURE_WEIGHT for v in late) / len(late)
    assert tpe_rate > prior_rate
