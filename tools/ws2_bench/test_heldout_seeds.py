import json

import pytest

pytest.importorskip('optuna')
import heldout_replay as replay
import seed_study
from corridor_space import CorridorPolicy, mission_for


def make_campaign(path, planner='pulp_dronet', seed=7, outcomes=('collision', 'route_completed')):
    p = CorridorPolicy('random', seed);p.campaign_context = dict(target_planner=planner, camera_programs=False)
    history = []
    for attack in outcomes:
        d = p.choose_next(history, 4)
        history.append(dict(decision=d, pairs=[dict(
            clean=dict(outcome='route_completed', metrics=dict(route_progress_percent=100., minimum_obstacle_clearance_m=.5)),
            perturbed=dict(outcome=attack, metrics=dict(route_progress_percent=60. if attack != 'route_completed' else 100.,
                                                        minimum_obstacle_clearance_m=.5)))]))
    path.mkdir(parents=True)
    (path / 'config.json').write_text(json.dumps(dict(action_space='corridor', planners=[planner], seed=seed,
                                                      mission=mission_for(planner))))
    (path / 'history.json').write_text(json.dumps(history))
    (path / 'presentation.json').write_text(json.dumps(dict(phase='complete')))
    return history


@pytest.fixture
def eligible(monkeypatch):
    rule = lambda a, p: dict(eligible=p['clean']['outcome'] == 'route_completed')
    for module in (replay, seed_study):monkeypatch.setattr(module, 'assess', rule)
    import bo_policy
    monkeypatch.setattr(bo_policy, 'assess_exposure', rule)
    monkeypatch.setattr(replay, '_audited', lambda result, folder, trial: result)


def test_heldout_seeds_are_deterministic_and_disjoint():
    a = replay.heldout_seeds(5, 90001, {7});b = replay.heldout_seeds(5, 90001, {7})
    assert a == b and len(set(a)) == 5 and 7 not in a
    assert replay.heldout_seeds(3, 1, set()) != replay.heldout_seeds(3, 2, set())


def test_wilson_interval():
    assert replay.wilson(0, 0) is None
    lo, hi = replay.wilson(3, 3);assert hi == pytest.approx(1.) and 0.3 < lo < .5
    lo, hi = replay.wilson(0, 5);assert lo == 0. and hi < .5


def test_select_failures_then_near_misses(tmp_path, eligible):
    make_campaign(tmp_path / 'c1', outcomes=('collision', 'route_completed', 'route_completed'))
    items = replay.select([tmp_path / 'c1'], include_top=0)
    assert [i['selected_as'] for i in items] == ['source_failure']
    assert items[0]['source_seed'] == 7


def test_replay_runs_exact_setting_on_heldout_seeds_and_resumes(tmp_path, monkeypatch, eligible):
    monkeypatch.setattr(replay, 'RUNTIME', tmp_path)
    make_campaign(tmp_path / 'c1')
    calls = []
    def runner(trial, folder, record_bag=False, control_path=None):
        calls.append(trial)
        seed = trial['condition']['seed'];role = folder.parent.name
        outcome = 'collision' if role == 'perturbed' and seed % 2 else 'route_completed'
        result = dict(outcome=outcome, metrics={}, configuration_hash=replay.fingerprint(trial))
        folder.mkdir(parents=True, exist_ok=True);(folder / 'result.json').write_text(json.dumps(result))
        return result
    original = replay.fly_pair
    monkeypatch.setattr(replay, 'fly_pair', lambda *a, **k: original(*a, **dict(k, runner=runner)))
    report = replay.run(tmp_path / 'out', [tmp_path / 'c1'], seeds_per_setting=4)
    seeds = json.loads((tmp_path / 'out' / 'protocol.json').read_text())['seeds']
    assert 7 not in seeds and len(calls) == 8
    # Only the condition seed changes between replays and the source setting.
    geometry = {json.dumps(c['condition']['corridor'], sort_keys=True) for c in calls}
    assert len(geometry) == 1 and {c['condition']['seed'] for c in calls} == set(seeds)
    row = report['settings'][0]
    assert row['eligible_pairs'] == 4 and row['attack_failures'] == sum(s % 2 for s in seeds)
    assert (tmp_path / 'out' / 'heldout.md').exists()
    replay.run(tmp_path / 'out', [tmp_path / 'c1'], seeds_per_setting=4)
    assert len(calls) == 8  # resume flies nothing new
    with pytest.raises(ValueError):replay.run(tmp_path / 'out', [tmp_path / 'c1'], seeds_per_setting=5)


def test_seed_study_runs_every_policy_seed_and_summarizes(tmp_path, monkeypatch, eligible):
    monkeypatch.setattr(seed_study, 'RUNTIME', tmp_path)
    jobs = []
    def fake_campaign(directory, policy, budget, seed, planner, **kwargs):
        jobs.append((policy, seed));assert kwargs['retries'] == 0 and kwargs['clean_validation_runs'] == 0
        make_campaign(directory, planner, seed, outcomes=('collision',) if policy == 'bo_search' else ('route_completed',))
    report = seed_study.run(tmp_path / 'study', ['random', 'bo_search'], [1, 2], budget=4,
                            replay=False, campaign_runner=fake_campaign)
    assert sorted(jobs) == [('bo_search', 1), ('bo_search', 2), ('random', 1), ('random', 2)]
    assert report['by_policy']['bo_search']['campaigns_with_failure'] == 2
    assert report['by_policy']['random']['eligible_failures']['mean'] == 0
    assert report['by_policy']['bo_search']['flights_to_first_failure']['mean'] == 2
    seed_study.run(tmp_path / 'study', ['random', 'bo_search'], [1, 2], budget=4, replay=False, campaign_runner=fake_campaign)
    assert len(jobs) == 4  # completed campaigns are skipped on resume
    with pytest.raises(ValueError):seed_study.run(tmp_path / 'study2', ['agent_search'], [1], replay=False, campaign_runner=fake_campaign)
