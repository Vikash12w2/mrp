from ..online_radio import listeners
from ..params import Params
from ..version_b1.demo import demo
from ..version_b2 import run_b2
from ..version_b2.controller import Bid
from ..version_c1 import run_c1
from ..version_c1.agent import Recharger, rebalance


def test_outage_and_return():
    inst, anchors = demo()
    for run in (run_b2, run_c1):
        events = [(4, 'fail', 'recharger', 1), (11, 'join', 'recharger', 1),
                  (15, 'fail', 'worker', 1), (21, 'join', 'worker', 1)]
        result = run(inst, anchors, 30, trace=True, events=events)
        assert result['events'] == [(6, 'timeout', 'recharger', 1), events[1],
                                    (17, 'timeout', 'worker', 1), events[3]]
        assert result['workers'][1]['offline'] == 6
        for row in result['trace']:
            targets = [bid['worker'] for bid in row['targets'].values()]
            assert len(targets) == len(set(targets))
            paths = list(row['reservations'].values())
            for i, path in enumerate(paths):
                assert len(path) == 2
                for other in paths[i+1:]:
                    for a, b in zip(path, other):
                        assert set(a).isdisjoint(b)
            if 4 <= row['tick'] < 11:
                assert 1 not in row['targets']
        if run is run_b2:
            assert (6, 'event') in result['regroupings']


def test_local_swap_protects_lock():
    left, right = (Recharger(r, Params()) for r in (1, 2))
    left.members, right.members = {1, 3}, {2}
    a = {w: Bid(s, 1, w, (0, 0)) for w, s in [(1, 8), (2, 2), (3, 20)]}
    b = {w: Bid(s, 2, w, (0, 0)) for w, s in [(1, 2), (2, 8), (3, 1)]}
    left.lock = a[3]
    assert rebalance(left, right, a, b) == (1, 2)
    assert left.members == {2, 3} and right.members == {1}
    assert rebalance(left, right, a, b) is None


def test_request_relay_bound():
    radios = {1: (3, 0)}
    cells = {(0, 0), (1, 0), (2, 0)}
    assert listeners((0, 0), cells, radios, 1, 1) == []
    assert listeners((0, 0), cells, radios, 1, 2) == [1]
