"""Tick-driven recharger decisions over a shared, synchronous bid exchange."""
from dataclasses import dataclass, field, replace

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
    depleted_wait: int = 0


@dataclass(frozen=True, order=True)
class Bid:
    score: float
    recharger: int
    worker: int
    meeting_cell: Cell
    dispatch_slack: int = field(default=0, compare=False, kw_only=True)
    arrival_ticks: int | None = field(default=None, compare=False, kw_only=True)
    can_defer: bool = field(default=False, compare=False, kw_only=True)

    @property
    def navigation_goal(self):
        return self.meeting_cell


def worker_priority(bid):
    return bid.dispatch_slack, bid.score, bid.worker, bid.recharger


def allocate(offers):
    """Rank workers by urgency using their lowest-cost available recharger."""
    while offers:
        best = {}
        for bid in offers:
            if bid.worker not in best or bid < best[bid.worker]:
                best[bid.worker] = bid
        winner = min(best.values(), key=worker_priority)
        yield winner
        offers = [bid for bid in offers if bid.worker != winner.worker and bid.recharger != winner.recharger]


def record_depleted_wait(ages, states, charging):
    for wid in ages:
        state = states.get(wid)
        if state and wid not in charging and state.charge < state.next_step_cost:
            ages[wid] += 1
        else:
            ages[wid] = 0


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
    latest_visit = -1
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
                last_visit = arrival + ((empty - arrival) // length) * length
                if last_visit - distance >= 2:
                    latest_visit = max(latest_visit, last_visit)
            elif offset == empty % length:
                options.append((max(distance, empty), distance, dest))
    if not options:
        return None
    arrival, distance, dest = min(options)
    score = (params.u1 * max(0, arrival - empty) + params.u2 * distance
             + params.u3 * max(0, empty - arrival))
    return Bid(score, rid, worker.id, dest, dispatch_slack=empty - arrival - state.depleted_wait,
               arrival_ticks=arrival, can_defer=latest_visit >= arrival + 2)


def charge_due(spec, state, reserve=2, *, arrival=0, rate=None):
    remaining = steps_remaining(spec, state)
    if remaining is None or state.charge == state.capacity:
        return False
    quantum = min(rate if rate is not None else state.capacity, state.capacity)
    return state.capacity - state.charge >= quantum or remaining <= (arrival or 0) + reserve


def service_due(spec, state, bid, rate):
    if state.charge == state.capacity or not any(spec.req):
        return False
    return not bid.can_defer or charge_due(spec, state, arrival=bid.arrival_ticks, rate=rate)


def ranked_offers(grid, params, rid, start, inbox, bids, rate, depth, preferred=None):
    """Compare both orders of the most urgent pair using reachable meeting cells."""
    bids = list(bids.values() if isinstance(bids, dict) else bids)
    def priority(b):
        _, state = inbox[b.worker]
        # Once stranded, extra travel is no reason to jump ahead of an older request.
        if state.charge < state.next_step_cost:
            return (0, -state.depleted_wait, b.worker != preferred, b.score, b.worker)
        return (1, b.dispatch_slack, b.worker != preferred, b.score, b.worker)
    bids.sort(key=priority)
    if depth < 2 or len(bids) < 2:
        return bids
    a, b = bids[:2]
    def cost(first, second):
        w, s = inbox[first.worker]
        v, t = inbox[second.worker]
        if first.meeting_cell is None or first.arrival_ticks is None:
            return None
        at = forecast(w, s, first.arrival_ticks)
        finish = first.arrival_ticks + (s.capacity-at.charge+rate-1)//rate
        after = forecast(v, t, finish)
        travel = distances(grid, [first.meeting_cell])
        follow = make_bid(grid, params, rid, v, after, travel)
        if follow is None:
            return None
        wait1 = s.depleted_wait + max(0, first.arrival_ticks - steps_remaining(w, s))
        wait2 = t.depleted_wait + max(0, finish + follow.arrival_ticks - steps_remaining(v, t))
        return max(wait1, wait2), wait1 + wait2, first.worker != preferred, first.score + follow.score
    ab, ba = cost(a, b), cost(b, a)
    if ab is not None and ba is not None and ba < ab:
        bids[:2] = b, a
    return bids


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
        self.preferred = {}
        self.tick = -1

    def decide(self, tick, positions, broadcasts, *, inactive=(), request_listeners=None, bid_trace=None,
               bundle_depth=2):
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
        offers = {}
        targets = {}
        for r, position in sorted(positions.items()):
            if r in inactive:
                continue
            travel = distances(self.inst, [position])
            available = []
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
                if bid and bid_trace is not None:
                    bid_trace.append(bid)
                if bid and r in self.locks:
                    targets[r] = bid
                elif bid and service_due(self.workers[wid], state, bid, self.inst.delta_max):
                    available.append(bid)
            inbox = {b.worker: (self.workers[b.worker], live[b.worker]) for b in available}
            offers[r] = ranked_offers(self.inst, self.params, r, position, inbox, available,
                                      self.inst.delta_max, bundle_depth, self.preferred.get(r))
        while offers:
            proposals = {}
            for r, choices in offers.items():
                first = next((b for b in choices if b.worker not in locked), None)
                if first:
                    proposals.setdefault(first.worker, []).append(first)
            if not proposals:
                break
            for wid, choices in proposals.items():
                bid = min(choices)
                self.locks[bid.recharger] = targets[bid.recharger] = bid
                locked.add(wid)
                del offers[bid.recharger]
        return targets

def forecast(spec, report, ticks):
    affordable = steps_remaining(spec, report)
    moves = ticks if affordable is None else min(ticks, affordable)
    cycles, extra = divmod(moves, len(spec.loop))
    used = cycles * sum(spec.req) + sum(spec.req[(report.loop_index+i) % len(spec.loop)] for i in range(extra))
    index = (report.loop_index + moves) % len(spec.loop)
    return replace(report, position=spec.loop[index], loop_index=index, charge=report.charge-used,
                   next_step_cost=spec.req[index], tick=report.tick+ticks,
                   depleted_wait=report.depleted_wait + ticks - moves)


def marginal_bids(grid, params, inbox, start, previous, elapsed, delta_max, claimed):
    if previous.meeting_cell is None:
        return
    worker, state = inbox[previous.worker]
    distance = distances(grid, [start]).get(previous.meeting_cell)
    if distance is None:
        return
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
        metadata = {bid: (finish, origin) for bid, finish, origin in offers}
        for bid in allocate(list(metadata)):
            finish, origin = metadata[bid]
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
