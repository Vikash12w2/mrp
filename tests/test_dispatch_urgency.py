from dataclasses import replace

from ..version_b1.demo import demo
from ..version_b1.geometry import distances
from ..version_b2.controller import Bid, WorkerBroadcast, allocate, make_bid, record_depleted_wait
from ..version_c1.agent import Recharger
from ..version_c2.agent import contest
from ..params import Params


def test_urgency_selects_worker_and_cost_selects_recharger():
    near = Bid(0.1, 1, 1, (0, 0), dispatch_slack=5)
    urgent = Bid(2, 1, 2, (1, 1), dispatch_slack=-3)
    slower = replace(urgent, recharger=2, score=6, dispatch_slack=-7)
    assert list(allocate([near, urgent, slower])) == [urgent]
    assert contest({1: [near, urgent], 2: [slower]}, 3) == {1: urgent}
    agent = Recharger(1, Params())
    inbox = {b.worker: (None, WorkerBroadcast(0, b.worker, (0, 0), 0, 1, 8, 1))
             for b in (near, urgent)}
    assert agent.select({1: near, 2: urgent}, {1: [(2, near.score, 1)], 2: [(2, urgent.score, 1)]}, inbox) == urgent


def test_blocked_worker_ages_without_changing_its_cost_bid():
    inst, anchors = demo()
    w = inst.workers[0]
    state = WorkerBroadcast(3, w.id, w.loop[0], 0, 0, w.fch, w.req[0])
    ages = {w.id: 0}
    travel = distances(inst, [anchors[1]])
    initial = make_bid(inst, Params(), 1, w, state, travel)
    record_depleted_wait(ages, {w.id: state}, {})
    aged = make_bid(inst, Params(), 1, w, replace(state, depleted_wait=ages[w.id]), travel)
    assert aged.dispatch_slack == initial.dispatch_slack - 1
    assert aged.score == initial.score
    record_depleted_wait(ages, {w.id: state}, {w.id: 1})
    assert ages[w.id] == 0
