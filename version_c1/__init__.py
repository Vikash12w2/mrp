"""Synchronous radio transport, local sensors, and simulated C1 physics."""
from collections import Counter
from dataclasses import asdict
from ..model import cheb
from ..online_motion import execute_tick
from ..online_radio import listeners
from ..online_events import RobotEvents
from ..online_navigation import StaticMapGuidance
from ..params import Params
from ..version_b2.controller import record_depleted_wait, WorkerBroadcast, tentative_claims
from .agent import LocalGrid, Recharger, rebalance, transfer_overdue


def run_c1(inst, anchors, steps=None, params=None, *, trace=False, relay_hops=2, events=(), bundle_depth=2):
    params = params or Params()
    if bundle_depth < 1:
        raise ValueError('bundle depth must be positive')
    steps = inst.T if steps is None else steps
    radius = params.R_s
    if steps < 1 or inst.delta_max <= 0 or radius < 1 or relay_hops < 0:
        raise ValueError('require positive steps, sensing radius and charging rate, and nonnegative relay hops')
    positions = dict(anchors)
    starts = list(positions.values()) + [w.loop[0] for w in inst.workers]
    if (len(anchors) != inst.n_rech or len(starts) != len(set(starts))
            or any(not inst.free(c) for c in starts)):
        raise ValueError('provide distinct free starting cells for every robot')
    agents = {r: Recharger(r, params) for r in positions}
    static_map = StaticMapGuidance(inst.xmax, inst.ymax, inst.prims, inst.obstacles)
    phase = {w.id: 0 for w in inst.workers}
    depleted_wait = dict.fromkeys(phase, 0)
    energy = {w.id: w.fch for w in inst.workers}
    stats = {w.id: Counter(moving=0, charging=0, waiting=0, energy_received=0) for w in inst.workers}
    travel = Counter(dict.fromkeys(positions, 0))
    lifecycle = RobotEvents(events, phase, anchors, params.hb_period * params.k_missed)
    events, history, notices, swaps, handoffs = [], [], [], [], []
    arrivals, previous_charging = set(), {}

    for tick in range(steps):
        before = {r: set(a.members) for r, a in agents.items()}
        changes = lifecycle.advance(tick)
        notices.extend(changes)
        for _, action, kind, robot in changes:
            if kind == 'recharger' and action == 'timeout':
                agents[robot] = Recharger(robot, params)
        active = {r: a for r, a in agents.items() if lifecycle.alive('recharger', r)}
        radios = {r: positions[r] for r in active}
        workers = [w for w in inst.workers if lifecycle.alive('worker', w.id)]
        for r in agents.keys() - active.keys():
            # An offline radio cannot renew the current tick's leases.
            agents[r].members.clear()
            agents[r].lock = None
        states = {w.id: WorkerBroadcast(tick, w.id, w.loop[phase[w.id]], phase[w.id],
                  energy[w.id], w.fch, w.req[phase[w.id]], depleted_wait[w.id]) for w in workers}
        cells = {s.position for s in states.values()}
        inbox = {r: {} for r in agents}
        for w in workers:
            for r in listeners(states[w.id].position, cells, radios, radius, relay_hops):
                inbox[r][w.id] = w, states[w.id]
        occupied_cells = set(positions.values()) | {w.loop[phase[w.id]] for w in inst.workers}
        grids, bids, packets = {}, {}, {}
        for r, agent in active.items():
            x, y = positions[r]
            free = frozenset((i,j) for i in range(x-radius,x+radius+1)
                             for j in range(y-radius,y+radius+1) if inst.free((i,j)))
            grids[r] = LocalGrid(inst.xmax, inst.ymax, inst.prims, free, static_map)
            agent.sense(grids[r], positions[r], occupied_cells)
            bids[r] = agent.offers(grids[r], positions[r], inbox[r], tick)
        for r in sorted(active):
            for other in sorted(active):
                if r >= other or not ({r, other} & arrivals) or cheb(radios[r], radios[other]) > params.R_c:
                    continue
                for _ in range(params.K_swap):
                    change = rebalance(active[r], active[other], bids[r], bids[other])
                    if not change:
                        break
                    swaps.append((tick, r, other, change))
        for r, agent in active.items():
            for wid, bid in bids[r].items():
                priority = 0 if agent.lock and agent.lock.worker == wid else 1 if wid in agent.members else 2
                packets.setdefault(wid, []).append((priority, bid.score, r))
        # Model a passive echo of bid packets along the same bounded radio
        # paths. Only bidders on that broadcast receive its packet list.
        targets = {}
        for r, agent in active.items():
            replies = {wid: tuple(packets[wid]) for wid in bids[r]}
            target = agent.select(bids[r], replies, inbox[r], grid=grids[r], pos=positions[r],
                                  rate=inst.delta_max, depth=bundle_depth)
            if target:
                targets[r] = target
        for wid, owner, helper in transfer_overdue(active, targets, bids, packets, inbox, inst.delta_max):
            handoffs.append((tick, wid, owner, helper))
        for r, agent in agents.items():
            for wid in sorted(before[r] - agent.members):
                events.append((tick, 'release', wid, r))
            for wid in sorted(agent.members - before[r]):
                events.append((tick, 'join', wid, r))
        candidates = {r: (grids[r], params, {w: inbox[r][w] for w in active[r].members & inbox[r].keys()},
                          positions[r]) for r in targets}
        tentative = tentative_claims(targets, candidates, inst.delta_max, bundle_depth)
        for r, sequence in tentative.items():
            if sequence and active[r].preferred is None:
                active[r].preferred = sequence[0].worker
        charging = {b.worker:r for r,b in targets.items() if cheb(positions[r], states[b.worker].position)==1}
        arrivals = {r for wid, r in charging.items() if previous_charging.get(r) != wid}
        previous_charging = {r: wid for wid, r in charging.items()}
        searches = {r: a.search for r, a in active.items() if a.search}
        paths = execute_tick(inst, active, radios, positions, states, grids, targets | searches, charging,
                             phase, energy, stats, travel, params)
        record_depleted_wait(depleted_wait, states, charging)
        if trace:
            history.append(dict(tick=tick, received={r:sorted(m) for r,m in inbox.items()},
                                broadcasts=[asdict(state) for state in states.values()],
                                end_charge=dict(energy),
                                bids={r: [asdict(b) for b in offers.values()] for r, offers in bids.items()},
                                coalitions={r: sorted(a.members) for r, a in agents.items()},
                                locks={r: a.lock.worker for r, a in agents.items() if a.lock},
                                targets={r:asdict(b) for r,b in targets.items()},
                                searches={r: dict(worker=b.worker, waypoint=b.navigation_goal)
                                          for r, b in searches.items()},
                                preferred={r:a.preferred for r,a in active.items() if a.preferred is not None},
                                tentative={r: [asdict(b) for b in seq] for r, seq in tentative.items()},
                                charging=charging, reservations=paths, end_positions=dict(positions), worker_phases=dict(phase)))
    groups = {r:sorted(a.members) for r,a in agents.items()}
    total = steps * len(stats)
    moving = sum(w['moving'] for w in stats.values())
    charged = sum(w['charging'] for w in stats.values())
    result = dict(version='C1', ticks=steps, workers=stats, final_charge=energy, travel_steps=travel,
                  groups=groups, unassigned=sorted(set(stats).difference(*groups.values())),
                  events=notices, swaps=swaps, handoffs=handoffs, membership_events=events, hard_eff=100*moving/total if total else None,
                  soft_eff=100*(moving+charged)/total if total else None)
    if trace:
        result['trace'] = history
    return result
