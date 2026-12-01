from dataclasses import replace
from pathlib import Path

import pytest

from .. import version_c2
from ..model import WorkerSpec, cheb, load_instance
from ..online_navigation import LocalGrid
from ..params import Params
from ..version_b1.demo import demo
from ..version_b2.controller import Bid, WorkerBroadcast
from ..version_c2 import run_c2
from ..version_c2.agent import Recharger, contest


def test_contested_request_tie_and_loser_rebids():
    def bid(score, r, w):
        return Bid(score, r, w, (0, 0))
    offers = {2: [bid(1, 2, 1), bid(3, 2, 2)], 1: [bid(1, 1, 1)]}
    assert {r: b.worker for r, b in contest(offers, 2).items()} == {1: 1, 2: 2}
    assert set(contest(offers, 1)) == {1}


def test_coalition_free_recovery_and_reservations():
    inst, anchors = demo()
    events = [(8, 'fail', 'recharger', 1), (30, 'join', 'recharger', 1),
              (35, 'fail', 'worker', 2), (40, 'join', 'worker', 2)]
    result = run_c2(inst, anchors, 60, events=events, trace=True)
    assert 'groups' not in result
    assert result['events'] == [(10, 'timeout', 'recharger', 1), events[1],
                                (37, 'timeout', 'worker', 2), events[3]]
    assert result['workers'][2]['offline'] == 5
    for row in result['trace']:
        claims = list(row['locks'].values())
        claims.extend(b['worker'] for seq in row['tentative'].values() for b in seq)
        assert len(claims) == len(set(claims))
        for r, bid in row['targets'].items():
            assert bid['worker'] in row['received'][r]
        if 8 <= row['tick'] < 30:
            assert 1 not in row['targets']
        paths = list(row['reservations'].values())
        if len(paths) == 2:
            assert all(set(a).isdisjoint(b) for a, b in zip(*paths))
    assert all(stats['charging'] > 0 for stats in result['workers'].values())


def test_base13_regains_contact_and_charges_both_workers():
    source = Path(__file__).resolve().parents[1] / 'examples/input-random-30'
    inst = replace(load_instance(str(source), 2, 1, 8), xmax=18, ymax=18)
    pos = (7, 10)
    result = run_c2(inst, {1: pos}, 30, Params(R_s=6), trace=True)
    found = set()
    for row in result['trace']:
        search = row['reacquiring'].get(1)
        if search:
            assert search['worker'] not in row['received'][1]
            assert 1 not in row['targets']
            assert cheb(search['waypoint'], pos) <= 6
            found.add(search['worker'])
        for worker, charger in row['charging'].items():
            assert worker in row['received'][charger]
        pos = row['end_positions'][1]
    assert 1 in found
    assert all(s['charging'] > 0 for s in result['workers'].values())


def test_only_single_recharger_can_skip_unseen_lease_guard():
    single = Recharger(1, Params(), solo=True)
    multi = Recharger(1, Params())
    multi.first_seen[3] = 50
    assert single.eligible(3, 50, 3)
    assert not multi.eligible(3, 50, 3)
    multi.leases[3] = (2, 54)
    assert not multi.eligible(3, 52, 3)
    assert multi.eligible(3, 54, 3)


@pytest.mark.parametrize('rejoin_tick', [4, 5])
def test_lapsed_holder_does_not_renew_when_a_new_radio_path_opens(monkeypatch, rejoin_tick):
    inst, _ = demo()
    worker = WorkerSpec(1, 2, ((10, 10),), (2,))
    inst = replace(inst, xmax=20, ymax=12, workers=(worker,), obstacles=frozenset())
    anchors = {1: (0, 0), 2: (20, 0)}
    # R1 last hears W1 at tick 1. R2 gains a path at tick 2 and may
    # acquire at tick 4, even when R1 returns at that exact boundary.
    paths = iter([(1, 2), (1,), (2,), (2,), (1, 2), (1, 2)])
    def deliver(source, workers, radios, radius, hops):
        return [r for r in next(paths) if r in radios]
    monkeypatch.setattr(version_c2, 'listeners', deliver)
    events = [(3, 'fail', 'recharger', 1), (rejoin_tick, 'join', 'recharger', 1)]
    rows = run_c2(inst, anchors, 6, Params(R_s=4), events=events, trace=True)['trace']
    assert rows[1]['locks'] == {1: 1}
    assert rows[4]['locks'] == {2: 1}
    assert rows[5]['locks'] == {2: 1}
    assert all(len(row['targets']) <= 1 for row in rows)


def test_fresh_but_unroutable_packets_do_not_renew_a_lock_forever():
    inst, _ = demo()
    pos = (0, 0)
    grid = LocalGrid(5, 5, inst.prims, frozenset({pos}))
    spec = WorkerSpec(1, 8, ((4, 4),), (1,))
    agent = Recharger(1, Params(), solo=True)
    agent.lock = Bid(2, 1, 1, (3, 4))
    agent.last_seen[1] = 0
    for tick in range(1, 4):
        state = WorkerBroadcast(tick, 1, (4, 4), 0, 0, 8, 1)
        agent.sense(grid, pos, {pos})
        assert not agent.observe(tick, grid, pos, {1: (spec, state)}, timeout=3)
        assert bool(agent.lock) == (tick < 3)


def test_c2_revalidates_the_queued_worker_and_protects_a_low_incumbent():
    agent = Recharger(1, Params(), solo=True)
    spec = WorkerSpec(1, 20, ((0, 0),), (1,))
    report = WorkerBroadcast(0, 1, (0, 0), 0, 0, 20, 1, 5)
    bids = {w: Bid(1, 1, w, (0, 1), arrival_ticks=0, can_defer=True) for w in (1, 2)}
    inbox = {w: (replace(spec, id=w), replace(report, worker_id=w)) for w in (1, 2)}
    agent.next_worker = 2
    choices = agent.choices(0, None, (0, 1), inbox, bids, 3, 5, 1)
    assert choices == [bids[2], bids[1]]
    inbox[2] = (inbox[2][0], replace(inbox[2][1], charge=19, depleted_wait=0))
    assert agent.choices(1, None, (0, 1), inbox, bids, 3, 5, 1) == [bids[1]]
    agent.lock = bids[1]
    assert not agent.safe_to_divert(inbox, bids)
    agent.lock = bids[2]
    assert agent.safe_to_divert(inbox, bids)


def test_lock_holder_leaves_only_when_rescue_first_is_cheaper():
    from ..online_navigation import LocalGrid, StaticMapGuidance
    from ..version_b1.demo import demo
    from ..version_b2.controller import Bid, WorkerBroadcast
    from ..version_c2.agent import Recharger
    inst, _ = demo()
    guide = StaticMapGuidance(inst.xmax, inst.ymax, inst.prims, inst.obstacles)
    grid = LocalGrid(inst.xmax, inst.ymax, inst.prims, frozenset(), guide)
    own_spec, lost_spec = inst.workers   # loops around (1, 1) and (5, 1)

    def leaves(pos, lost_waited, lost_weight=2.0):
        agent = Recharger(1, Params(scout_lost_weight=lost_weight))
        agent.lock = Bid(0, 1, own_spec.id, (1, 0))
        own = WorkerBroadcast(0, own_spec.id, own_spec.loop[0], 0, 4, own_spec.fch, 1)
        lost = WorkerBroadcast(0, lost_spec.id, lost_spec.loop[0], 0, 0, lost_spec.fch, 1,
                               depleted_wait=lost_waited)
        agent.missing = {lost_spec.id: (lost_spec, lost)}
        return agent.worth_leaving(grid, pos, {own_spec.id: (own_spec, own)}, (lost_spec.id, None, lost_waited), 2)

    assert leaves((3, 0), lost_waited=0)        # closer to the stranded worker: rescue it first
    assert not leaves((0, 0), lost_waited=0)    # beside its own worker, rescue can wait
    assert not leaves((0, 0), lost_waited=4)    # close call at the default weight: stay
    assert leaves((0, 0), lost_waited=4, lost_weight=4.0)   # a heavier stranded-wait weight tips it
