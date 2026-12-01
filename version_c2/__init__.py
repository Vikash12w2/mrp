"""Version C2. Rechargers rebid on locally received requests each tick."""
from collections import Counter
from dataclasses import asdict

from ..model import cheb
from ..online_events import RobotEvents
from ..online_motion import execute_tick
from ..online_radio import listeners
from ..params import Params
from ..version_b2.controller import Bid, record_depleted_wait, WorkerBroadcast
from ..online_navigation import LocalGrid, StaticMapGuidance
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
    static_map = StaticMapGuidance(inst.xmax, inst.ymax, inst.prims, inst.obstacles)
    solo = len(anchors) == 1
    agents = {r: Recharger(r, params, solo=solo) for r in anchors}
    phase = {w.id: 0 for w in inst.workers}
    depleted_wait = dict.fromkeys(phase, 0)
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
                agents[robot] = Recharger(robot, params, solo=solo)
        active = {r: a for r, a in agents.items() if lifecycle.alive('recharger', r)}
        # Leases also expire while their endpoint is offline.
        for r in agents.keys() - active.keys():
            agents[r].expire_lock(tick, timeout, {})
        radios = {r: positions[r] for r in active}
        workers = [w for w in inst.workers if lifecycle.alive('worker', w.id)]
        states = {w.id: WorkerBroadcast(tick, w.id, w.loop[phase[w.id]], phase[w.id],
                  energy[w.id], w.fch, w.req[phase[w.id]], depleted_wait[w.id]) for w in workers}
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
            grids[r] = LocalGrid(inst.xmax, inst.ymax, inst.prims, visible, static_map)
            agent.sense(grids[r], positions[r], occupied_cells)
            offers[r] = agent.observe(tick, grids[r], positions[r], inbox[r], timeout)

        def announce(r, w, *, release=False):
            # Passive echo along the request path. Workers store no owner.
            for listener in recipients.get(w, ()):
                leases = active[listener].leases
                if release:
                    if leases.get(w, (None, -1))[0] == r:
                        del leases[w]
                elif listener != r:
                    leases[w] = (r, tick + timeout)

        # A delayed, blocked, or overdue holder can transfer directly to a
        # faster idle bidder listening to the same request.
        for r in sorted(active):
            agent = active[r]
            if not agent.lock:
                continue
            w = agent.lock.worker
            eta = agent.eta.get(w)
            if w not in inbox[r]:
                continue
            state = inbox[r][w][1]
            if (eta is not None and eta - agent.expected_arrival < handoff_delay
                    and state.charge >= state.next_step_cost):
                continue
            alternatives = [(other.eta[w], s) for s in recipients[w]
                            if (other := active[s]).lock is None and w in other.eta
                            and (eta is None or eta - other.eta[w] >= handoff_delay)]
            if alternatives:
                new_eta, s = min(alternatives)
                announce(r, w, release=True)
                agent.lock = None
                active[s].lock = offers[s][w]
                active[s].expected_arrival = new_eta
                handoffs.append((tick, w, r, s))

        targets, scouts, choices = {}, {}, {}
        for r, agent in active.items():
            if agent.lock and agent.lock.worker in inbox[r]:
                w = agent.lock.worker
                announce(r, w)
                if w in offers[r]:
                    targets[r] = offers[r][w]
        for r, agent in active.items():
            if agent.lock and agent.lock.worker not in inbox[r]:
                search = agent.scout(tick, grids[r], radios[r], agent.lock.worker)
                if search:
                    scouts[r] = search
                continue
            if not agent.safe_to_divert(inbox[r], offers[r]):
                continue
            ranked = agent.choices(tick, grids[r], radios[r], inbox[r], offers[r],
                                   timeout, inst.delta_max, bundle_depth)
            if agent.lock:
                ranked = [b for b in ranked if b.worker != agent.lock.worker and b.dispatch_slack <= 0]
            search = agent.scout(tick, grids[r], radios[r])
            fresh_wait = max((inbox[r][b.worker][1].depleted_wait for b in ranked), default=-1)
            # A lock holder leaves only when rescuing first is the cheaper weighted order.
            if (search and (not agent.lock or agent.worth_leaving(grids[r], radios[r], inbox[r], search,
                                                                   inst.delta_max))
                    and (not ranked or search[2] > fresh_wait + timeout)):
                if agent.lock:
                    announce(r, agent.lock.worker, release=True)
                    targets.pop(r, None)
                    agent.lock = None
                scouts[r] = search
            else:
                choices[r] = ranked

        # Safe-to-divert incumbents retain their old job unless they win a
        # rescue auction. Every service change uses the same request echo.
        for r, bid in contest(choices, params.K_round, ranked=True).items():
            agent = active[r]
            if agent.lock:
                announce(r, agent.lock.worker, release=True)
            agent.expected_arrival = agent.eta[bid.worker]
            agent.lock = bid
            targets[r] = bid
            announce(r, bid.worker)
        candidates = {r: (grids[r], params,
                          {w: entry for w, entry in inbox[r].items()
                           if w == first.worker or (entry[1].charge < entry[1].capacity
                                                   and active[r].eligible(w, tick, timeout))})
                      for r, first in targets.items()}
        tentative, exchanged = bundles(targets, candidates, inst.delta_max, bundle_depth,
                                      params.K_round, radios, params.R_c, params.K_swap)
        for r, seq in tentative.items():
            if seq:
                active[r].next_worker = seq[0].worker
                active[r].next_expires = tick + timeout + 1
        swaps.extend((tick, *swap) for swap in exchanged)
        charging = {b.worker: r for r, b in targets.items() if cheb(radios[r], states[b.worker].position) == 1}
        routes = {**targets, **{r: Bid(0, r, w, waypoint) for r, (w, waypoint, _) in scouts.items()}}
        paths = execute_tick(inst, active, radios, positions, states, grids, routes, charging,
                             phase, energy, stats, travel, params)
        locks = {r: a.lock.worker for r, a in agents.items() if a.lock}
        claims = {r: ([locks[r]] if r in locks else []) + [b.worker for b in tentative.get(r, ())]
                  for r in agents}
        record_depleted_wait(depleted_wait, states, charging)
        if trace:
            history.append(dict(tick=tick, received={r: sorted(msg) for r, msg in inbox.items()},
                                locks=locks, arrival_estimates={r: active[r].eta[b.worker] for r, b in targets.items()},
                                broadcasts=[asdict(state) for state in states.values()],
                                end_charge=dict(energy),
                                bids={r: [asdict(b) for b in bids.values()] for r, bids in offers.items()},
                                auction_candidates={r: [b.worker for b in bids] for r, bids in choices.items()},
                                reacquiring={r: dict(worker=w, waypoint=waypoint) for r, (w, waypoint, _) in scouts.items()},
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
