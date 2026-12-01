"""Version C2. Rechargers rebid on locally received requests each tick."""
from collections import Counter
from dataclasses import asdict

from ..model import cheb
from ..online_events import RobotEvents
from ..online_motion import execute_tick
from ..online_radio import listeners
from ..params import Params
from ..version_b2.controller import WorkerBroadcast
from ..online_navigation import LocalGrid
from .agent import Recharger, bundles, contest


def run_c2(inst, anchors, steps=None, params=None, *, trace=False, relay_hops=2,
           events=(), bundle_depth=2, handoff_delay=None):
    params = params or Params()
    steps = inst.T if steps is None else steps
    radius = params.R_s
    if min(steps, radius, bundle_depth, inst.delta_max, params.K_round,
           params.hb_period, params.k_missed) < 1 or relay_hops < 0 or params.K_swap < 0:
        raise ValueError('invalid C2 horizon, rate, radius, or negotiation parameters')
    positions = dict(anchors)
    starts = list(positions.values()) + [w.loop[0] for w in inst.workers]
    if (len(positions) != inst.n_rech or len(set(starts)) != len(starts)
            or any(not inst.free(c) for c in starts)):
        raise ValueError('provide distinct free starting cells for every robot')
    agents = {r: Recharger(r, params) for r in anchors}
    phase = {w.id: 0 for w in inst.workers}
    energy = {w.id: w.fch for w in inst.workers}
    stats = {w: Counter(moving=0, charging=0, waiting=0, energy_received=0) for w in phase}
    travel = Counter(dict.fromkeys(anchors, 0))
    timeout = params.hb_period * params.k_missed
    handoff_delay = timeout if handoff_delay is None else handoff_delay
    if handoff_delay < 1:
        raise ValueError("handoff delay must be positive")
    lifecycle = RobotEvents(events, phase, anchors, timeout)
    history, notices, swaps, handoffs = [], [], [], []
    for tick in range(steps):
        changes = lifecycle.advance(tick)
        notices.extend(changes)
        for _, action, kind, robot in changes:
            if action == 'timeout' and kind == 'recharger':
                agents[robot] = Recharger(robot, params)
        active = {r: a for r, a in agents.items() if lifecycle.alive('recharger', r)}
        radios = {r: positions[r] for r in active}
        workers = [w for w in inst.workers if lifecycle.alive('worker', w.id)]
        states = {w.id: WorkerBroadcast(tick, w.id, w.loop[phase[w.id]], phase[w.id],
                  energy[w.id], w.fch, w.req[phase[w.id]]) for w in workers}
        cells = {state.position for state in states.values()}
        inbox = {r: {} for r in active}
        recipients = {}
        for w in workers:
            recipients[w.id] = listeners(states[w.id].position, cells, radios, radius, relay_hops)
            for r in recipients[w.id]:
                inbox[r][w.id] = w, states[w.id]
        occupied_cells = set(positions.values()) | {w.loop[phase[w.id]] for w in inst.workers}
        grids, offers = {}, {}
        for r, agent in active.items():
            x, y = positions[r]
            visible = frozenset((i, j) for i in range(x-radius, x+radius+1)
                                for j in range(y-radius, y+radius+1) if inst.free((i, j)))
            grids[r] = LocalGrid(inst.xmax, inst.ymax, inst.prims, visible)
            agent.sense(grids[r], positions[r], occupied_cells)
            offers[r] = agent.observe(tick, grids[r], positions[r], inbox[r], timeout)

        def announce(r, w):
            # Passive echo along the request path. Workers store no owner.
            for listener in recipients.get(w, ()):
                if listener != r:
                    active[listener].leases[w] = tick + timeout

        # A delayed holder may explicitly transfer its lock to an idle bidder
        # on the same request. The synchronous transfer precedes new auctions.
        for r in sorted(active):
            agent = active[r]
            if not agent.lock:
                continue
            w = agent.lock.worker
            eta = agent.eta.get(w)
            if eta is None or eta - agent.expected_arrival < handoff_delay:
                continue
            alternatives = [(other.eta[w], s) for s in recipients[w]
                            if (other := active[s]).lock is None and w in other.eta
                            and eta - other.eta[w] >= handoff_delay]
            if alternatives:
                new_eta, s = min(alternatives)
                agent.lock = None
                active[s].lock = offers[s][w]
                active[s].expected_arrival = new_eta
                handoffs.append((tick, w, r, s))

        targets = {}
        for r, agent in active.items():
            if agent.lock and agent.lock.worker in inbox[r]:
                w = agent.lock.worker
                announce(r, w)
                if w in offers[r]:
                    targets[r] = offers[r][w]
        choices = {r: [b for w, b in offers[r].items() if a.eligible(w, tick, timeout)]
                   for r, a in active.items() if a.lock is None}
        for r, bid in contest(choices, params.K_round).items():
            active[r].expected_arrival = active[r].eta[bid.worker]
            active[r].lock = bid
            targets[r] = bid
            announce(r, bid.worker)
        candidates = {r: (grids[r], params,
                          {w: entry for w, entry in inbox[r].items()
                           if w == first.worker or active[r].eligible(w, tick, timeout)})
                      for r, first in targets.items()}
        tentative, exchanged = bundles(targets, candidates, inst.delta_max, bundle_depth,
                                      params.K_round, radios, params.R_c, params.K_swap)
        swaps.extend((tick, *swap) for swap in exchanged)
        charging = {b.worker: r for r, b in targets.items() if cheb(radios[r], states[b.worker].position) == 1}
        paths = execute_tick(inst, active, radios, positions, states, grids, targets, charging,
                             phase, energy, stats, travel, params)
        locks = {r: a.lock.worker for r, a in agents.items() if a.lock}
        claims = {r: ([locks[r]] if r in locks else []) + [b.worker for b in tentative.get(r, ())]
                  for r in agents}
        if trace:
            history.append(dict(tick=tick, received={r: sorted(msg) for r, msg in inbox.items()},
                                locks=locks, arrival_estimates={r: active[r].eta[b.worker] for r, b in targets.items()},
                                targets={r: asdict(b) for r, b in targets.items()},
                                tentative={r: [asdict(b) for b in seq] for r, seq in tentative.items()},
                                charging=charging, reservations=paths, end_positions=dict(positions), worker_phases=dict(phase)))
    total = steps * len(stats)
    moving = sum(s['moving'] for s in stats.values())
    charged = sum(s['charging'] for s in stats.values())
    result = dict(version='C2', ticks=steps, claims=claims, events=notices, swaps=swaps, handoffs=handoffs,
                  workers=stats, final_charge=energy, travel_steps=travel,
                  hard_eff=100*moving/total if total else None,
                  soft_eff=100*(moving+charged)/total if total else None)
    if trace:
        result['trace'] = history
    return result
