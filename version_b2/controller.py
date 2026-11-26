"""Tick-driven recharger decisions over a shared, synchronous bid exchange."""
from dataclasses import dataclass, replace

from ..model import Cell
from ..params import Params
from ..version_b1.geometry import charging_cells, distances, group_box


@dataclass(frozen=True)
class WorkerBroadcast:
    tick: int
    worker_id: int
    position: Cell
    loop_index: int
    charge: int
    capacity: int
    next_step_cost: int


@dataclass(frozen=True, order=True)
class Bid:
    score: float
    recharger: int
    worker: int
    meeting_cell: Cell

    @property
    def navigation_goal(self):
        return self.meeting_cell


def steps_remaining(worker, state):
    """Number of affordable edges starting at the reported loop phase."""
    cycle_cost = sum(worker.req)
    if cycle_cost == 0:
        return None
    cycles, energy = divmod(state.charge, cycle_cost)
    steps = cycles * len(worker.loop)
    while energy >= worker.req[(state.loop_index + steps) % len(worker.loop)]:
        energy -= worker.req[(state.loop_index + steps) % len(worker.loop)]
        steps += 1
    return steps


def make_bid(inst, params, rid, worker, state, travel):
    empty = steps_remaining(worker, state)
    if empty is None:
        return None
    # Each loop phase recurs. Compute its earliest reachable visit directly.
    length = len(worker.loop)
    options = []
    for offset in range(min(empty + 1, length)):
        cell = worker.loop[(state.loop_index + offset) % length]
        for dest in charging_cells(inst, cell):
            if dest not in travel:
                continue
            distance = travel[dest]
            cycles = max(0, (distance - offset + length - 1) // length)
            arrival = offset + cycles * length
            if arrival <= empty:
                options.append((arrival, distance, dest))
            elif offset == empty % length:
                options.append((max(distance, empty), distance, dest))
    if not options:
        return None
    arrival, distance, dest = min(options)
    score = (params.u1 * max(0, arrival - empty) + params.u2 * distance
             + params.u3 * max(0, empty - arrival))
    return Bid(score, rid, worker.id, dest)


class RechargerController:
    def __init__(self, inst, anchors, groups, params=None):
        self.inst = inst
        self.params = params or Params()
        self.workers = {w.id: w for w in inst.workers}
        self.owner = {w: r for r, members in groups.items() for w in members}
        self.boxes = {r: group_box(inst, anchors[r], [self.workers[w] for w in members])
                      for r, members in groups.items()}
        self.locks = {}
        self.last_seen = {}
        self.tick = -1

    def decide(self, tick, positions, broadcasts, *, inactive=(), request_listeners=None):
        if tick <= self.tick:
            raise ValueError('decision ticks must increase')
        live = {}
        for state in broadcasts:
            if state.tick != tick:
                continue
            w = self.workers[state.worker_id]
            if (state.worker_id in live or not 0 <= state.loop_index < len(w.loop)
                    or state.position != w.loop[state.loop_index] or state.capacity != w.fch
                    or not 0 <= state.charge <= w.fch or state.next_step_cost != w.req[state.loop_index]):
                raise ValueError(f'inconsistent broadcast for worker {w.id}')
            live[w.id] = state
        self.tick = tick
        self.last_seen.update(dict.fromkeys(live, tick))
        timeout = self.params.hb_period * self.params.k_missed
        for r, lock in list(self.locks.items()):
            state = live.get(lock.worker)
            if (r not in positions or tick - self.last_seen[lock.worker] >= timeout
                    or (state and state.charge == state.capacity)):
                del self.locks[r]
        locked = {lock.worker for lock in self.locks.values()}
        offers = []
        targets = {}
        for r, position in sorted(positions.items()):
            if r in inactive:
                continue
            travel = distances(self.inst, [position])
            x0, x1, y0, y1 = self.boxes[r]
            for wid, state in live.items():
                if state.charge == state.capacity:
                    continue
                if (wid not in self.owner and request_listeners is not None
                        and r not in request_listeners.get(wid, ())):
                    continue
                if r in self.locks:
                    if self.locks[r].worker != wid:
                        continue
                elif wid in locked or (wid in self.owner and self.owner[wid] != r and not
                        (x0 <= state.position[0] <= x1 and y0 <= state.position[1] <= y1)):
                    continue
                bid = make_bid(self.inst, self.params, r, self.workers[wid], state, travel)
                if bid and r in self.locks:
                    targets[r] = bid
                elif bid:
                    offers.append(bid)
        for bid in sorted(offers):
            if bid.recharger not in self.locks and bid.worker not in locked:
                self.locks[bid.recharger] = targets[bid.recharger] = bid
                locked.add(bid.worker)
        return targets

def forecast(spec, report, ticks):
    affordable = steps_remaining(spec, report)
    moves = ticks if affordable is None else min(ticks, affordable)
    cycles, extra = divmod(moves, len(spec.loop))
    used = cycles * sum(spec.req) + sum(spec.req[(report.loop_index+i) % len(spec.loop)] for i in range(extra))
    index = (report.loop_index + moves) % len(spec.loop)
    return replace(report, position=spec.loop[index], loop_index=index, charge=report.charge-used,
                   next_step_cost=spec.req[index], tick=report.tick+ticks)


def marginal_bids(grid, params, inbox, start, previous, elapsed, delta_max, claimed):
    if previous.meeting_cell is None:
        return
    worker, state = inbox[previous.worker]
    distance = distances(grid, [start])[previous.meeting_cell]
    arrival = elapsed + distance
    # The worker can revisit the meeting neighborhood on later laps.
    remaining = steps_remaining(worker, state)
    intercepts = []
    for offset, cell in enumerate(worker.loop):
        if previous.meeting_cell not in charging_cells(grid, cell):
            continue
        first = (offset - state.loop_index) % len(worker.loop)
        visit = first + max(0, (arrival-first+len(worker.loop)-1)//len(worker.loop))*len(worker.loop)
        if visit <= remaining:
            intercepts.append(visit)
        elif remaining % len(worker.loop) == first:
            intercepts.append(max(arrival, remaining))
    if not intercepts:
        return
    arrival = min(intercepts)
    energy = forecast(worker, state, arrival).charge
    finish = arrival + (state.capacity-energy+delta_max-1)//delta_max
    travel = distances(grid, [previous.meeting_cell])
    for wid, (spec, report) in inbox.items():
        if wid in claimed:
            continue
        bid = make_bid(grid, params, previous.recharger, spec, forecast(spec, report, finish), travel)
        if bid:
            overdue = max(0, finish - steps_remaining(spec, report))
            yield replace(bid, score=bid.score + params.u1*overdue), finish, previous.meeting_cell


def tentative_claims(targets, candidates, delta_max, depth, reserved=()):
    """Extend locked first targets in synchronous marginal-bid rounds.

    candidates maps each recharger to its grid, weights and eligible telemetry.
    Future workers follow affordable loop edges and then wait for service.
    """
    claimed = set(reserved) | {bid.worker for bid in targets.values()}
    sequences = {r: [] for r in targets}
    tails = {r: (bid, 0) for r, bid in targets.items()}
    for _ in range(depth - 1):
        offers = []
        for r, (previous, elapsed) in tails.items():
            grid, params, inbox, start = candidates[r]
            offers.extend(marginal_bids(grid, params, inbox, start, previous, elapsed, delta_max, claimed))
        tails = {}
        for bid, finish, origin in sorted(offers):
            r = bid.recharger
            if r in tails or bid.worker in claimed:
                continue
            claimed.add(bid.worker)
            sequences[r].append(bid)
            tails[r] = bid, finish
            grid, params, inbox, _ = candidates[r]
            candidates[r] = grid, params, inbox, origin
        if not tails:
            break
    return sequences
