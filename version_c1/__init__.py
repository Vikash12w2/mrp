"""Synchronous radio transport, local sensors, and simulated C1 physics."""
from collections import Counter
from dataclasses import asdict
from ..model import cheb
from ..online_motion import execute_tick
from ..online_radio import listeners
from ..online_events import RobotEvents
from ..params import Params
from ..version_b2.controller import WorkerBroadcast, tentative_claims
from .agent import LocalGrid, Recharger, rebalance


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
    phase = {w.id: 0 for w in inst.workers}
    energy = {w.id: w.fch for w in inst.workers}
    stats = {w.id: Counter(moving=0, charging=0, waiting=0, energy_received=0) for w in inst.workers}
    travel = Counter(dict.fromkeys(positions, 0))
    lifecycle = RobotEvents(events, phase, anchors, params.hb_period * params.k_missed)
    events, history, notices, swaps = [], [], [], []
    arrivals, previous_charging = set(), set()

    for tick in range(steps):
        notices.extend(lifecycle.advance(tick))
        active = {r: a for r, a in agents.items() if lifecycle.alive('recharger', r)}
        radios = {r: positions[r] for r in active}
        workers = [w for w in inst.workers if lifecycle.alive('worker', w.id)]
        for r in agents.keys() - active.keys():
            if tick - lifecycle.down['recharger', r] + 1 >= lifecycle.timeout:
                agents[r].members.clear()
                agents[r].lock = None
        states = {w.id: WorkerBroadcast(tick, w.id, w.loop[phase[w.id]], phase[w.id],
                  energy[w.id], w.fch, w.req[phase[w.id]]) for w in workers}
        cells = {s.position for s in states.values()}
        inbox = {r: {} for r in agents}
        for w in workers:
            for r in listeners(states[w.id].position, cells, radios, radius, relay_hops):
                inbox[r][w.id] = w, states[w.id]
        occupied_cells = set(positions.values()) | {w.loop[phase[w.id]] for w in inst.workers}
        grids, bids, packets = {}, {}, {}
        before = {r: set(a.members) for r, a in agents.items()}
        for r, agent in active.items():
            x, y = positions[r]
            free = frozenset((i,j) for i in range(x-radius,x+radius+1)
                             for j in range(y-radius,y+radius+1) if inst.free((i,j)))
            grids[r] = LocalGrid(inst.xmax, inst.ymax, inst.prims, free)
            agent.sense(grids[r], positions[r], occupied_cells)
            bids[r] = agent.offers(grids[r], positions[r], inbox[r], tick)
        for r, agent in active.items():
            for wid in agent.members - bids[r].keys():
                owner, expires = agent.claims.get(wid, (None, -1))
                if owner != r or tick >= expires:
                    agent.members.remove(wid)
                    if agent.lock and agent.lock.worker == wid:
                        agent.lock = None
        for r in sorted(active):
            for other in sorted(active):
                if r >= other or not ({r, other} & arrivals) or cheb(radios[r], radios[other]) > params.R_c:
                    continue
                for _ in range(params.K_swap):
                    change = rebalance(active[r], active[other], bids[r], bids[other])
                    if not change:
                        break
                    swaps.append((tick, r, other, change))
        # Route an incumbent announcement only to bidders on the same request.
        announced = {wid: r for r, agent in active.items() for wid in agent.members & bids[r].keys()}
        for r, agent in active.items():
            for wid, bid in list(bids[r].items()):
                owner, expires = agent.claims.get(wid, (None, -1))
                if owner != r and tick < expires and announced.get(wid) != owner:
                    del bids[r][wid]
                    continue
                priority = 0 if agent.lock and agent.lock.worker == wid else 1 if wid in agent.members else 2
                packets.setdefault(wid, []).append((priority, bid.score, r))
        # Model a passive echo of bid packets along the same bounded radio
        # paths. Only bidders on that broadcast receive its packet list.
        targets = {}
        for r, agent in active.items():
            replies = {wid: tuple(packets[wid]) for wid in bids[r]}
            target = agent.select(bids[r], replies, inbox[r])
            for wid, replies_for_worker in replies.items():
                agent.claims[wid] = min(replies_for_worker)[2], tick + lifecycle.timeout
            if target:
                targets[r] = target
            for wid in sorted(before[r] - agent.members):
                events.append((tick, 'release', wid, r))
            for wid in sorted(agent.members - before[r]):
                events.append((tick, 'join', wid, r))
        candidates = {r: (grids[r], params, {w: inbox[r][w] for w in active[r].members & inbox[r].keys()},
                          positions[r]) for r in targets}
        tentative = tentative_claims(targets, candidates, inst.delta_max, bundle_depth)
        charging = {b.worker:r for r,b in targets.items() if cheb(positions[r], states[b.worker].position)==1}
        arrivals = set(charging.values()) - previous_charging
        previous_charging = set(charging.values())
        paths = execute_tick(inst, active, radios, positions, states, grids, targets, charging,
                             phase, energy, stats, travel, params)
        if trace:
            history.append(dict(tick=tick, received={r:sorted(m) for r,m in inbox.items()},
                                targets={r:asdict(b) for r,b in targets.items()},
                                tentative={r: [asdict(b) for b in seq] for r, seq in tentative.items()},
                                charging=charging, reservations=paths, end_positions=dict(positions), worker_phases=dict(phase)))
    groups = {r:sorted(a.members) for r,a in agents.items()}
    total = steps * len(stats)
    moving = sum(w['moving'] for w in stats.values())
    charged = sum(w['charging'] for w in stats.values())
    result = dict(version='C1', ticks=steps, workers=stats, final_charge=energy, travel_steps=travel,
                  groups=groups, unassigned=sorted(set(stats).difference(*groups.values())),
                  events=notices, swaps=swaps, membership_events=events, hard_eff=100*moving/total if total else None,
                  soft_eff=100*(moving+charged)/total if total else None)
    if trace:
        result['trace'] = history
    return result
