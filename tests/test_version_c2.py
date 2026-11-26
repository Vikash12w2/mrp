from ..version_b1.demo import demo
from ..version_b2.controller import Bid
from ..version_c2 import run_c2
from ..version_c2.agent import contest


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
