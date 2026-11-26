from dataclasses import replace

import pytest

from ..model import WorkerSpec, cheb
from ..params import Params
from ..version_b1.demo import demo
from ..version_c1 import run_c1
from ..version_c2 import run_c2


@pytest.mark.parametrize('run', [run_c1, run_c2])
def test_relay_guides_recharger_around_obstacle_to_service(run):
    inst, _ = demo()
    # Passive relay workers consume no energy. The distant worker stops
    # after one tick. The wall is initially beyond the recharger's sensors.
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
