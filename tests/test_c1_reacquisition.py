from dataclasses import replace
from pathlib import Path

from ..model import WorkerSpec, cheb, load_instance
from ..params import Params
from ..version_b2.controller import Bid, WorkerBroadcast
from ..version_c1 import run_c1
from ..version_c1.agent import Recharger, transfer_overdue


def test_remembered_second_worker_reacquired_in_base_13():
    source = Path(__file__).resolve().parents[1] / 'examples' / 'input-random-30'
    inst = replace(load_instance(str(source), 2, 1, 8), xmax=18, ymax=18)
    start, radius = (7, 10), 6
    result = run_c1(inst, {1: start}, 28, Params(R_s=radius), trace=True)
    seen_search = False
    charged_after_search = False
    position = start
    for row in result['trace']:
        search = row['searches'].get(1)
        if search and search['worker'] == 1:
            seen_search = True
            assert 1 not in row['received'][1]
            assert 1 not in row['locks'] and 1 not in row['charging']
            assert cheb(position, search['waypoint']) <= radius
        if seen_search and row['charging'].get(1) == 1:
            assert 1 in row['received'][1] and row['locks'][1] == 1
            charged_after_search = True
        position = row['end_positions'][1]
    assert seen_search and charged_after_search
    assert result['workers'][2]['charging'] > 0


def test_owner_transfers_each_overdue_worker_to_one_idle_bidder():
    agents = {r: Recharger(r, Params()) for r in (1, 2, 3)}
    agents[1].members = {1, 2, 3}
    bids = {r: {w: Bid(r, r, w, (1, 0), dispatch_slack=-2) for w in (1, 2, 3)}
            for r in agents}
    targets = {1: bids[1][1]}
    agents[1].lock = targets[1]
    packets = {w: [(1, 1, 1), (2, 2, 2), (2, 3, 3)] for w in (1, 2, 3)}
    states = {w: (WorkerSpec(w, 8, ((1, 1),), (1,)), WorkerBroadcast(1, w, (1, 1), 0, 0, 8, 1))
              for w in (1, 2, 3)}
    transfers = list(transfer_overdue(agents, targets, bids, packets, dict.fromkeys(agents, states), 2))
    assert transfers == [(2, 1, 2), (3, 1, 3)]
    assert all(agents[r].members == {r} and agents[r].lock.worker == r for r in agents)
    assert all(agent.claims == {2: 2, 3: 3} for agent in agents.values())
