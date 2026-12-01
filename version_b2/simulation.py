from collections import Counter, deque
from dataclasses import asdict
from functools import lru_cache

from ..online_radio import listeners
from ..online_events import RobotEvents
from ..model import cheb, worker_edge_cells
from ..version_b1.geometry import distances, neighbors, group_box
from ..version_b1.grouping import group_workers
from .controller import (RechargerController, WorkerBroadcast, forecast, make_bid, record_depleted_wait,
                         steps_remaining, tentative_claims, worker_priority)


def next_move(inst, start, goal, blocked):
    """First primitive of a shortest currently clear route."""
    if start != goal:
        queue = deque([start])
        first = {start: (start, {start})}
        while queue:
            cell = queue.popleft()
            for dest, sweep in neighbors(inst, cell):
                if dest in first or blocked & sweep:
                    continue
                first[dest] = (dest, sweep) if cell == start else first[cell]
                if dest == goal:
                    return first[dest]
                queue.append(dest)
    return start, {start}


def pass_intent(grid, pos, bid, charging):
    if charging or bid is None:
        return pos, {pos}
    return next_move(grid, pos, bid.navigation_goal, set())


def passing_cell(grid, pos, blocked, desired):
    for cell, sweep in neighbors(grid, pos):
        if cell not in desired and not sweep & blocked:
            return cell, sweep
    return pos, {pos}


def projected_transfer(controller, positions, reports, boundaries, travel_from):
    """Compare the next service visit of each group member with one unlocked worker transferred."""
    deadlines = {w: steps_remaining(controller.workers[w], state) for w, state in reports.items()}
    held = {r: lock.worker for r, lock in controller.locks.items()
            if lock.worker not in reports or reports[lock.worker].charge < reports[lock.worker].capacity}
    protected = set(held.values())
    # An endpoint still waiting for a missing worker's heartbeat cannot offer help yet.
    groups = {r: frozenset(w for w, owner in controller.owner.items() if owner == r and
                           w not in protected and deadlines.get(w) is not None)
              for r in positions if r not in held or held[r] in reports}

    @lru_cache(None)
    def queue_delay(r, members):
        remaining = set(members)
        locked = held.get(r)
        if locked is not None:
            remaining.add(locked)
        elapsed, origin = 0, positions[r]
        waits = []
        while remaining:
            bids = []
            for w in ([locked] if locked is not None else sorted(remaining)):
                spec = controller.workers[w]
                state = forecast(spec, reports[w], elapsed)
                bid = make_bid(controller.inst, controller.params, r, spec, state, travel_from(origin))
                if bid is not None:
                    bids.append(bid)
            if not bids:
                break
            chosen = min(bids, key=worker_priority)
            w = chosen.worker
            arrival = elapsed + chosen.arrival_ticks
            waits.append(reports[w].depleted_wait + max(0, arrival - deadlines[w]))
            energy = forecast(controller.workers[w], reports[w], arrival).charge
            refill = (reports[w].capacity - energy + controller.inst.delta_max - 1) // controller.inst.delta_max
            elapsed, origin = arrival + refill, chosen.meeting_cell
            remaining.remove(w)
            locked = None
        return len(remaining), max(waits, default=0), sum(waits)

    def fleet_delay(queues):
        return sum(v[0] for v in queues), max(v[1] for v in queues), sum(v[2] for v in queues)

    if len(groups) < 2:
        return None
    baseline = {r: queue_delay(r, members) for r, members in groups.items()}
    before = fleet_delay(baseline.values())
    best = None
    for donor, members in groups.items():
        for receiver in groups.keys() - {donor}:
            if donor not in boundaries and receiver not in boundaries:
                continue
            for w in members:
                revised = dict(baseline)
                revised[donor] = queue_delay(donor, members - {w})
                revised[receiver] = queue_delay(receiver, groups[receiver] | {w})
                after = fleet_delay(revised.values())
                # Require a reachable service and a material decrease in projected waiting.
                if after[0] > before[0] or (after[0] == before[0] and
                        (after[1] > before[1] or before[2] - after[2] < 2)):
                    continue
                candidate = after, w, donor, receiver
                if best is None or candidate < best:
                    best = candidate
    if best is not None:
        after, w, donor, receiver = best
        fields = ('unreachable_workers', 'longest_wait', 'total_wait')
        return dict(worker=w, donor=donor, receiver=receiver,
                    projected_before=dict(zip(fields, before)), projected_after=dict(zip(fields, after)))


def run_b2(inst, anchors, steps=None, params=None, *, trace=False, events=(), relay_hops=2, bundle_depth=2,
           grouping_timeout_ms=0, progress=None):
    if bundle_depth < 1:
        raise ValueError('bundle depth must be positive')
    steps = inst.T if steps is None else steps
    if steps < 1:
        raise ValueError('steps must be positive')
    if progress:
        progress('B2 initial grouping started')
    groups = group_workers(inst, anchors, params, timeout_ms=grouping_timeout_ms)
    if progress:
        progress(f'B2 initial grouping {groups.status} in {groups.seconds:.2f}s {groups.reason}'.rstrip())
    report = dict(grouping_status=groups.status, groups=groups.grouping.groups,
                  unassigned=groups.grouping.unclaimed, ticks=0)
    if groups.status != 'OPTIMAL':
        return dict(report, reason=groups.reason)
    controller = RechargerController(inst, anchors, groups.grouping.groups, params)
    report.update(simulate_online(inst, anchors, steps, controller, trace, events, relay_hops, bundle_depth,
                                  grouping_timeout_ms=grouping_timeout_ms, progress=progress))
    return report


def simulate_online(inst, anchors, steps, controller, trace=False, events=(), relay_hops=2, bundle_depth=2,
                    *, grouping_timeout_ms=0, progress=None):
    report = {}
    positions = dict(anchors)
    phase = {w.id: 0 for w in inst.workers}
    depleted_wait = dict.fromkeys(phase, 0)
    charge = {w.id: w.fch for w in inst.workers}
    starts = [w.loop[0] for w in inst.workers] + list(anchors.values())
    if len(set(starts)) != len(starts):
        raise ValueError('worker and recharger starting cells must be distinct')
    metrics = {w.id: Counter(moving=0, waiting=0, charging=0, energy_received=0)
               for w in inst.workers}
    history = []
    travel = Counter(dict.fromkeys(anchors, 0))
    if relay_hops < 0:
        raise ValueError("relay hops must be nonnegative")
    lifecycle = RobotEvents(events, phase, anchors, controller.params.hb_period * controller.params.k_missed)
    changes, regroupings = [], []
    load_transfers = []
    proposed_transfer = None
    pending = dict(controller.owner)
    travel_from = lru_cache(maxsize=64)(lambda cell: distances(inst, [cell]))
    next_imbalance_check = 0
    regrouping_attempts = []
    previous_charging = set()
    arrived = set()
    ready = set()
    for tick in range(steps):
        notices = lifecycle.advance(tick)
        changes.extend(notices)
        active = {r: pos for r, pos in positions.items() if lifecycle.alive('recharger', r)}
        workers = [w for w in inst.workers if lifecycle.alive('worker', w.id)]
        live = {w.id: WorkerBroadcast(tick, w.id, w.loop[phase[w.id]], phase[w.id],
                                      charge[w.id], w.fch, w.req[phase[w.id]], depleted_wait[w.id]) for w in workers}
        # A stopped recharger's lock remains exclusive during the detection window.
        known = {r: pos for r, pos in positions.items()
                 if tick - lifecycle.down.get(('recharger', r), tick) < lifecycle.timeout - 1
                 or lifecycle.alive('recharger', r)}
        boundaries = arrived | {r for r, lock in controller.locks.items() if r in active and
                                lock.worker in live and charge[lock.worker] == live[lock.worker].capacity}
        unclaimed = live.keys() - controller.owner.keys()
        idle = active.keys() - controller.locks.keys()
        regroup_unclaimed = (boundaries and idle and tick >= next_imbalance_check and
                             any(charge[w] < live[w].next_step_cost for w in unclaimed))
        # A regrouping that did not finish leaves workers assigned to a
        # recharger whose failure was already detected. Retry after the backoff.
        orphaned = tick >= next_imbalance_check and any(
            wid in pending and pending[wid] not in known for wid in live)
        if notices or regroup_unclaimed or orphaned:
            trigger = 'event' if notices else 'imbalance' if regroup_unclaimed else 'orphaned'
            if progress:
                progress(f'B2 tick {tick}/{steps} {trigger} regrouping started')
            grouping = group_workers(inst.sub(workers, len(active)), active, controller.params,
                                     timeout_ms=grouping_timeout_ms)
            regrouping_attempts.append(dict(tick=tick, trigger=trigger, status=grouping.status,
                                            reason=grouping.reason, seconds=grouping.seconds))
            if progress:
                progress(f'B2 tick {tick}/{steps} regrouping {grouping.status} '
                         f'in {grouping.seconds:.2f}s {grouping.reason}'.rstrip())
            next_imbalance_check = tick + lifecycle.timeout
            if grouping.status == 'UNKNOWN':
                # Give dispatch time to change the situation before retrying a costly solve.
                next_imbalance_check = tick + max(lifecycle.timeout, 20)
            if grouping.status == 'OPTIMAL':
                pending = {wid: r for r, members in grouping.grouping.groups.items() for wid in members}
                proposed_transfer = None
                ready.clear()
                regroupings.append((tick, trigger))
        elif boundaries and tick >= next_imbalance_check and pending == controller.owner and len(active) > 1:
            transfer = projected_transfer(controller, active, live, boundaries, travel_from)
            next_imbalance_check = tick + lifecycle.timeout
            if transfer:
                pending[transfer['worker']] = transfer['receiver']
                proposed_transfer = dict(proposed_tick=tick, applied_tick=None, **transfer)
                load_transfers.append(proposed_transfer)
                ready.clear()
        # Locked groups adopt new assignments at a service boundary. Idle
        # endpoints and groups whose owner failed can adopt immediately.
        busy = {r for r, lock in controller.locks.items() if r in known and charge[lock.worker] < controller.workers[lock.worker].fch}
        ready.update(anchors.keys() - busy)
        ready.update(boundaries)
        locked_workers = {controller.locks[r].worker for r in busy}
        for wid in controller.workers:
            old, new = controller.owner.get(wid), pending.get(wid)
            if old != new and wid not in locked_workers and {old, new} - {None} <= ready:
                if new is None:
                    controller.owner.pop(wid, None)
                else:
                    controller.owner[wid] = new
                if proposed_transfer and wid == proposed_transfer['worker']:
                    proposed_transfer['applied_tick'] = tick
                    regroupings.append((tick, 'projected_wait'))
                    proposed_transfer = None
                for endpoint in {old, new} & active.keys():
                    members = [w for w in workers if controller.owner.get(w.id) == endpoint]
                    controller.boxes[endpoint] = group_box(inst, active[endpoint], members)

        sources = {s.position for s in live.values()}
        requests = {wid: listeners(s.position, sources, active, controller.params.R_s, relay_hops)
                    for wid, s in live.items() if wid not in controller.owner}
        bid_trace = [] if trace else None
        targets = controller.decide(tick, known, live.values(), inactive=set(known) - set(active),
                                    request_listeners=requests, bid_trace=bid_trace, bundle_depth=bundle_depth)
        candidates = {}
        for r in targets:
            x0, x1, y0, y1 = controller.boxes[r]
            eligible = {wid: (controller.workers[wid], state) for wid, state in live.items()
                        if wid == targets[r].worker or controller.owner.get(wid) == r or r in requests.get(wid, ())
                        or (wid in controller.owner and x0 <= state.position[0] <= x1
                            and y0 <= state.position[1] <= y1)}
            candidates[r] = inst, controller.params, eligible, positions[r]
        tentative = tentative_claims(targets, candidates, inst.delta_max, bundle_depth,
                                     (b.worker for b in controller.locks.values()))
        controller.preferred = {r: seq[0].worker for r, seq in tentative.items() if seq}
        charging = {b.worker: r for r, b in targets.items()
                    if cheb(positions[r], live[b.worker].position) == 1}
        arrived = set(charging.values()) - previous_charging
        previous_charging = set(charging.values())
        occupied = set(positions.values()) | {w.loop[phase[w.id]] for w in inst.workers}
        desired = set()
        for w in sorted(inst.workers, key=lambda w: w.id):
            if w.id not in live:
                metrics[w.id]["offline"] += 1
                continue
            s = live[w.id]
            stats = metrics[w.id]
            if w.id in charging:
                energy = min(inst.delta_max, w.fch - s.charge)
                charge[w.id] += energy
                stats['energy_received'] += energy
                stats['charging'] += 1
                continue
            sweep = worker_edge_cells(inst, w, s.loop_index)
            if s.charge >= s.next_step_cost and all(inst.free(c) for c in sweep):
                desired.update(sweep)
                if not sweep.intersection(occupied - {s.position}):
                    occupied.update(sweep)
                    charge[w.id] -= s.next_step_cost
                    phase[w.id] = (s.loop_index + 1) % len(w.loop)
                    stats['moving'] += 1
                    continue
            stats['waiting'] += 1
        future = set(occupied)
        reservations = {}
        priority = sorted(active, key=lambda r: (
            controller.locks[r].score if r in controller.locks else float('inf'), r))
        intents = {r: pass_intent(inst, positions[r], targets.get(r), r in charging.values())
                   for r in priority}
        origins = dict(positions)
        for r in priority:
            start = positions[r]
            blocked = (occupied | future) - {start}
            dest, sweep = start, {start}
            if r in targets and targets[r].worker not in charging:
                dest, sweep = next_move(inst, start, targets[r].navigation_goal, blocked)
            head_on = any(intents[r][0] == origins[j] and intents[j][0] == start
                          for j in priority if j != r)
            if head_on or (dest == start and start in desired and r not in charging.values()):
                dest, sweep = passing_cell(inst, start, blocked, desired)
            second = {dest}
            if r in targets and r not in charging.values():
                _, second = next_move(inst, dest, targets[r].navigation_goal, (future | occupied) - {start, dest})
            desired.update(second)
            future.update(second)
            reservations[r] = [sorted(sweep), sorted(second)]
            positions[r] = dest
            occupied.update(sweep)
            travel[r] += int(dest != start)
        record_depleted_wait(depleted_wait, live, charging)
        if trace:
            history.append(dict(tick=tick, broadcasts=[asdict(s) for s in live.values()],
                                bids=[asdict(b) for b in bid_trace],
                                request_listeners=requests, owners=dict(controller.owner),
                                locks={r: b.worker for r, b in controller.locks.items()},
                                end_charge=dict(charge),
                                targets={r: asdict(b) for r, b in targets.items()},
                                tentative={r: [asdict(b) for b in seq] for r, seq in tentative.items()},
                                charging=charging, reservations=reservations, end_positions=dict(positions), worker_phases=dict(phase)))
    groups = {r: sorted(w for w, owner in controller.owner.items() if owner == r) for r in anchors}
    report.update(groups=groups, unassigned=sorted(set(phase) - controller.owner.keys()), events=changes, regroupings=regroupings,
                  regrouping_attempts=regrouping_attempts, load_transfers=load_transfers)
    report.update(ticks=steps, workers=metrics, final_charge=charge, travel_steps=travel)
    if trace:
        report['trace'] = history
    return report
