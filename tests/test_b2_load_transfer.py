from dataclasses import replace

from ..model import WorkerSpec
from ..version_b1.demo import demo
from ..version_b1.geometry import distances
from ..version_b2.controller import Bid, RechargerController, WorkerBroadcast
from ..version_b2.simulation import projected_transfer


def test_two_busy_endpoints_can_transfer_a_waiting_worker_without_releasing_their_locks():
    inst, _ = demo()
    extra = WorkerSpec(3, 8, ((6, 3), (7, 3)), (1, 1))
    inst = replace(inst, workers=inst.workers + (extra,))
    positions = {1: (0, 1), 2: (6, 2)}
    controller = RechargerController(inst, positions, {1: [1, 3], 2: [2]})
    controller.locks = {r: Bid(0, r, r, cell) for r, cell in positions.items()}
    reports = {w.id: WorkerBroadcast(5, w.id, w.loop[0], 0, 0 if w.id == 3 else 7, w.fch, 1)
               for w in inst.workers}

    def travel(cell):
        return distances(inst, [cell])

    chosen = projected_transfer(controller, positions, reports, {1}, travel)
    assert (chosen['worker'], chosen['donor'], chosen['receiver']) == (3, 1, 2)
    assert chosen['projected_after']['total_wait'] < chosen['projected_before']['total_wait']
    assert projected_transfer(controller, positions, reports, set(), travel) is None
    controller.owner[3] = 2
    assert projected_transfer(controller, positions, reports, {1, 2}, travel) is None
