from types import SimpleNamespace

from ..runtime import verify
from ..twoshot import wrap


def _group(rid, period, robot_cells):
    """Robot cells are unique per step except at `hit`, where they hit (0, 0)."""
    return SimpleNamespace(rid=rid, live=True, anchor=(rid, rid), res=SimpleNamespace(M=period + 1, **robot_cells))


def test_conflict_after_old_3000_step_cap_is_found():
    a, b, when = 59, 61, 3500           # lcm(59, 61) = 3599
    hit_a, hit_b = wrap(when, a), wrap(when, b)
    sweep = {1: {tt: ({(0, 0)} if tt == hit_a else {(100, tt)}) for tt in range(1, a + 1)}}
    recharger = _group(1, a, dict(wpos={}, wsweep={}, rpos={1: None}, rsweep=sweep))
    worker = _group(2, b, dict(wpos={7: None}, rpos={}, rsweep={},
                               wsweep={7: {tt: ({(0, 0)} if tt == hit_b else {(200, tt)})
                                           for tt in range(1, b + 1)}}))
    conflicts = verify({1: recharger, 2: worker})
    assert [c[0] for c in conflicts] == [when]
