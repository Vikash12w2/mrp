from dataclasses import replace
from pathlib import Path

import pytest

from ..model import WorkerSpec, cheb, load_instance
from ..online_navigation import LocalGrid, StaticMapGuidance
from ..version_b2.controller import WorkerBroadcast
from ..version_c2.agent import Recharger
from ..params import Params
from ..version_b1.demo import demo
from ..version_c1 import run_c1
from ..version_c2 import run_c2


@pytest.mark.parametrize('run', [run_c1, run_c2])
def test_relay_guides_recharger_around_obstacle_to_service(run):
    inst, _ = demo()
    # Passive relay workers consume no energy. The distant worker stops
    # after one tick. The static wall is initially outside the local motion grid.
    workers = (WorkerSpec(1, 1, ((8, 2),), (1,)),
               WorkerSpec(2, 1, ((3, 2),), (0,)),
               WorkerSpec(3, 1, ((6, 2),), (0,)))
    inst = replace(inst, xmax=10, ymax=6, workers=workers, n_rech=1,
                   obstacles=frozenset({(4, 1), (4, 2), (4, 3)}))
    start = (0, 2)
    result = run(inst, {1: start}, 35, Params(R_s=3), trace=True)
    position = start
    approached = False
    for row in result['trace']:
        target = row['targets'].get(1)
        if target and target.get('approach_waypoint'):
            assert target['meeting_cell'] is None
            assert cheb(position, target['approach_waypoint']) <= 3
            if cheb(position, workers[0].loop[0]) > 3:
                approached = True
        for cell in row['reservations'][1][0]:
            assert inst.free(cell) and cheb(position, cell) <= 3
        if 1 in row['charging']:
            assert cheb(position, workers[0].loop[0]) == 1
        position = row['end_positions'][1]
    assert approached and result['workers'][1]['charging'] > 0
    direct = run(inst, {1: start}, 1, Params(R_s=3), relay_hops=0, trace=True)
    assert 1 not in direct['trace'][0]['received'][1]


def test_remote_static_wall_changes_only_the_local_waypoint():
    inst, _ = demo()
    start = (2, 4)
    visible = frozenset((x, y) for x in range(5) for y in range(2, 7))
    worker = WorkerSpec(1, 4, ((8, 4),), (1,))
    report = WorkerBroadcast(1, 1, (8, 4), 0, 0, 4, 1)
    for wall, waypoint in [(range(8), (4, 6)), (range(2, 11), (4, 2))]:
        static = StaticMapGuidance(10, 10, inst.prims, {(5, y) for y in wall})
        grid = LocalGrid(10, 10, inst.prims, visible, static)
        agent = Recharger(1, Params(R_s=2))
        agent.sense(grid, start, {start})
        assert agent.request_memory(0, {}) == {}
        bid = agent.service_bid(grid, start, worker, report, agent.local_travel)
        assert bid.meeting_cell is None and bid.approach_waypoint == waypoint
        assert cheb(start, waypoint) <= agent.params.R_s


def test_base15_stranded_worker_gets_a_reachable_docking_cell():
    source = Path(__file__).resolve().parents[1] / 'examples/input-random-30'
    inst = replace(load_instance(str(source), 6, 2, 8), xmax=18, ymax=18)
    start, stranded = (14, 15), (9, 15)
    spec = inst.workers[5]
    phase = spec.loop.index(stranded)
    state = WorkerBroadcast(132, 6, stranded, phase, 0, spec.fch, spec.req[phase])
    grid = LocalGrid(18, 18, inst.prims, frozenset(
        (x, y) for x in range(8, 19) for y in range(9, 19) if inst.free((x, y))))
    agent = Recharger(2, Params(R_s=6))
    agent.sense(grid, start, {start, stranded, (7, 5), (12, 10), (1, 14), (8, 4), (15, 16), (17, 3)})
    bid = agent.service_bid(grid, start, spec, state, agent.local_travel)
    assert (8, 15) not in agent.local_travel
    assert bid.meeting_cell in {(10, 14), (10, 15)} and bid.arrival_ticks == 2
