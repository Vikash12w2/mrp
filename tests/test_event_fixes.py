from types import SimpleNamespace

from ..online_events import RobotEvents
from ..version_b1.demo import demo
from ..version_b2 import simulation
from ..version_b2 import run_b2


def notices(events, ticks, timeout=3):
    lifecycle = RobotEvents(events, [1], [1], timeout)
    return [change for tick in range(ticks) for change in lifecycle.advance(tick)]


def test_return_before_timeout_is_not_announced():
    # Nobody noticed the outage, so there is nothing to undo.
    assert notices([(3, 'fail', 'recharger', 1), (4, 'join', 'recharger', 1)], 10) == []


def test_return_after_timeout_is_announced():
    assert notices([(3, 'fail', 'recharger', 1), (8, 'join', 'recharger', 1)], 10) == [
        (5, 'timeout', 'recharger', 1), (8, 'join', 'recharger', 1)]


def test_late_arriving_worker():
    # A late robot is modelled as fail@0 then join. If it arrives after the
    # timeout, the join is announced so B2 regroups it back in.
    assert notices([(0, 'fail', 'worker', 1), (5, 'join', 'worker', 1)], 8) == [
        (2, 'timeout', 'worker', 1), (5, 'join', 'worker', 1)]
    # If it arrives before anyone noticed it was missing, it keeps its initial group.
    assert notices([(0, 'fail', 'worker', 1), (1, 'join', 'worker', 1)], 8) == []


def test_second_outage_after_silent_return_is_still_detected():
    events = [(1, 'fail', 'worker', 1), (2, 'join', 'worker', 1),
              (5, 'fail', 'worker', 1), (10, 'join', 'worker', 1)]
    assert notices(events, 12) == [(7, 'timeout', 'worker', 1), (10, 'join', 'worker', 1)]


def test_b2_retries_orphans_when_failure_regrouping_does_not_finish(monkeypatch):
    real = simulation.group_workers
    calls = []

    def flaky(*args, **kwargs):
        calls.append(len(calls))
        if len(calls) == 2:  # the regrouping triggered by the failure
            return SimpleNamespace(status='UNKNOWN', reason='forced', seconds=0.0, grouping=None)
        return real(*args, **kwargs)

    monkeypatch.setattr(simulation, 'group_workers', flaky)
    inst, anchors = demo()
    result = run_b2(inst, anchors, 40, events=[(4, 'fail', 'recharger', 1)])
    attempts = [(a['tick'], a['trigger'], a['status']) for a in result['regrouping_attempts']]
    assert attempts[0] == (6, 'event', 'UNKNOWN')
    assert attempts[1] == (26, 'orphaned', 'OPTIMAL')     # after the 20-tick backoff
    assert len(attempts) == 2                              # no repeated solves once it succeeds
    assert result['groups'][1] == [] and sorted(result['groups'][2]) == [1, 2]
