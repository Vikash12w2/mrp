from collections import Counter, deque
from dataclasses import asdict

from ..online_radio import listeners
from ..online_events import RobotEvents
from ..model import cheb, worker_edge_cells
from ..version_b1.geometry import neighbors, group_box
from ..version_b1.grouping import group_workers
from .controller import RechargerController, WorkerBroadcast, tentative_claims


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


def run_b2(inst, anchors, steps=None, params=None, *, trace=False, events=(), relay_hops=2, bundle_depth=2):
    if bundle_depth < 1:
        raise ValueError('bundle depth must be positive')
    steps = inst.T if steps is None else steps
    if steps < 1:
        raise ValueError('steps must be positive')
    groups = group_workers(inst, anchors, params)
    report = dict(grouping_status=groups.status, groups=groups.grouping.groups,
                  unassigned=groups.grouping.unclaimed, ticks=0)
    if groups.status != 'OPTIMAL':
        return dict(report, reason=groups.reason)
    controller = RechargerController(inst, anchors, groups.grouping.groups, params)
    report.update(simulate_online(inst, anchors, steps, controller, trace, events, relay_hops, bundle_depth))
    return report


def simulate_online(inst, anchors, steps, controller, trace=False, events=(), relay_hops=2, bundle_depth=2):
    report = {}
    positions = dict(anchors)
    phase = {w.id: 0 for w in inst.workers}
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
    pending = dict(controller.owner)
    last_regroup = -lifecycle.timeout
    previous_charging = set()
    arrived = set()
    ready = set()
    for tick in range(steps):
        notices = lifecycle.advance(tick)
        changes.extend(notices)
        active = {r: pos for r, pos in positions.items() if lifecycle.alive('recharger', r)}
        workers = [w for w in inst.workers if lifecycle.alive('worker', w.id)]
        # A stopped recharger's lock remains exclusive during the detection window.
        known = {r: pos for r, pos in positions.items()
                 if tick - lifecycle.down.get(('recharger', r), tick) < lifecycle.timeout - 1
                 or lifecycle.alive('recharger', r)}
        delayed = {w.id for w in workers if charge[w.id] < w.req[phase[w.id]]}
        idle = set(active) - set(controller.locks)
        imbalance = arrived and idle and delayed and tick - last_regroup >= lifecycle.timeout
        if notices or imbalance:
            grouping = group_workers(inst.sub(workers, len(active)), active, controller.params)
            if grouping.status == 'OPTIMAL':
                pending = {wid: r for r, members in grouping.grouping.groups.items() for wid in members}
                ready.clear()
                regroupings.append((tick, 'event' if notices else 'imbalance'))
                last_regroup = tick
        # Locked groups adopt new assignments at a service boundary. Idle
        # endpoints and groups whose owner failed can adopt immediately.
        busy = {r for r, lock in controller.locks.items() if r in known and charge[lock.worker] < controller.workers[lock.worker].fch}
        ready.update(anchors.keys() - busy)
        ready.update(arrived)
        locked_workers = {controller.locks[r].worker for r in busy}
        for wid in controller.workers:
            old, new = controller.owner.get(wid), pending.get(wid)
            if old != new and wid not in locked_workers and {old, new} - {None} <= ready:
                if new is None:
                    controller.owner.pop(wid, None)
                else:
                    controller.owner[wid] = new
                for endpoint in {old, new} & active.keys():
                    members = [w for w in workers if controller.owner.get(w.id) == endpoint]
                    controller.boxes[endpoint] = group_box(inst, active[endpoint], members)

        live = {w.id: WorkerBroadcast(tick, w.id, w.loop[phase[w.id]], phase[w.id],
                                      charge[w.id], w.fch, w.req[phase[w.id]]) for w in workers}
        sources = {s.position for s in live.values()}
        requests = {wid: listeners(s.position, sources, active, controller.params.R_s, relay_hops)
                    for wid, s in live.items() if wid not in controller.owner}
        targets = controller.decide(tick, known, live.values(), inactive=set(known) - set(active),
                                    request_listeners=requests)
        candidates = {}
        for r in targets:
            x0, x1, y0, y1 = controller.boxes[r]
            eligible = {wid: (controller.workers[wid], state) for wid, state in live.items()
                        if controller.owner.get(wid) == r or r in requests.get(wid, ())
                        or (wid in controller.owner and x0 <= state.position[0] <= x1
                            and y0 <= state.position[1] <= y1)}
            candidates[r] = inst, controller.params, eligible, positions[r]
        tentative = tentative_claims(targets, candidates, inst.delta_max, bundle_depth,
                                     (b.worker for b in controller.locks.values()))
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
        if trace:
            history.append(dict(tick=tick, broadcasts=[asdict(s) for s in live.values()],
                                targets={r: asdict(b) for r, b in targets.items()},
                                tentative={r: [asdict(b) for b in seq] for r, seq in tentative.items()},
                                charging=charging, reservations=reservations, end_positions=dict(positions), worker_phases=dict(phase)))
    groups = {r: sorted(w for w, owner in controller.owner.items() if owner == r) for r in anchors}
    report.update(groups=groups, unassigned=sorted(set(phase) - controller.owner.keys()), events=changes, regroupings=regroupings)
    report.update(ticks=steps, workers=metrics, final_charge=charge, travel_steps=travel)
    if trace:
        report['trace'] = history
    return report
