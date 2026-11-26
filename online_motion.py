"""Shared synchronous motion, charging and local swept-cell reservations."""
from .model import cheb, worker_edge_cells
from .version_b2.simulation import next_move, pass_intent, passing_cell


def received_cells(receiver, messages, radio_range):
    cells = set()
    for sender, payload in messages:
        if cheb(receiver, sender) <= radio_range:
            cells.update(payload)
    return cells


def execute_tick(inst, active, radios, positions, states, grids, targets, charging,
                 phase, energy, stats, travel, params):
    radius = params.R_s
    # Workers announce their next swept cells. Nearby robots reserve in
    # deterministic ID slots. Each robot reads only its local cells.
    # Starts and subsequent reservations are radio messages from robot
    # slots. A pair of sweeps of radius R can intersect only when their
    # origins are within 2R, the reservation radio range.
    reservations = [(c, {c}) for c in {w.loop[phase[w.id]] for w in inst.workers} | set(positions.values())]
    intents = []
    for w in sorted(inst.workers, key=lambda w:w.id):
        if w.id not in states:
            stats[w.id]["offline"] += 1
            continue
        s = states[w.id]
        if w.id in charging:
            amount = min(inst.delta_max, w.fch-energy[w.id])
            energy[w.id] += amount
            stats[w.id]['charging'] += 1
            stats[w.id]['energy_received'] += amount
            continue
        sweep = worker_edge_cells(inst, w, phase[w.id])
        if energy[w.id] >= s.next_step_cost and all(inst.free(c) and cheb(c, s.position) <= radius for c in sweep):
            intents.append((s.position, sweep))
            blocked = received_cells(s.position, reservations, params.R_c) - {s.position}
            if not sweep & blocked:
                reservations.append((s.position, sweep))
                phase[w.id] = (phase[w.id]+1) % len(w.loop)
                energy[w.id] -= s.next_step_cost
                stats[w.id]['moving'] += 1
                continue
        stats[w.id]['waiting'] += 1
    future = list(reservations)
    paths = {}
    priority = sorted(active, key=lambda r: (active[r].lock.score if active[r].lock else float('inf'), r))
    route_intents = {r: pass_intent(grids[r], positions[r], targets.get(r), r in charging.values())
                     for r in priority}
    for r in priority:
        agent = active[r]
        pos = positions[r]
        visible = grids[r].visible_free
        occupied = received_cells(pos, reservations + future, params.R_c)
        desired = received_cells(pos, intents, params.R_c)
        dest, sweep = agent.move(grids[r], pos, targets.get(r), r in charging.values(),
                                 (visible & occupied) - {pos}, visible & desired)
        head_on = any(route_intents[r][0] == radios[j] and route_intents[j][0] == pos
                      for j in radios if j != r and cheb(pos, radios[j]) <= params.R_c)
        if head_on:
            dest, sweep = passing_cell(grids[r], pos, occupied - {pos}, desired)
        second = {dest}
        if r in targets and r not in charging.values():
            _, second = next_move(grids[r], dest, targets[r].navigation_goal, occupied - {pos, dest})
        intents.append((pos, second))
        future.append((pos, second))
        paths[r] = [sorted(sweep), sorted(second)]
        reservations.append((pos, sweep))
        positions[r] = dest
        travel[r] += int(dest != pos)
    return paths
