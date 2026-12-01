"""Coalition-free recharger agents and bounded synchronous request auctions."""
from collections import Counter, defaultdict

from ..model import cheb
from ..online_navigation import LocalNavigation, bid_priority
from ..version_b2.controller import (forecast, make_bid, marginal_bids, ranked_offers, service_due,
                                     steps_remaining, worker_priority)


class Recharger(LocalNavigation):
    def __init__(self, rid, params, *, solo=False):
        self.id = rid
        self.params = params
        self.visits = Counter()
        self.lock = None
        self.expected_arrival = None
        self.unroutable_since = None
        self.eta = {}
        self.last_seen = {}
        self.first_seen = {}
        self.leases = {}
        self.solo = solo
        self.next_worker = None
        self.next_expires = -1

    @property
    def hold_position(self):
        return self.lock is not None

    def expire_lock(self, tick, timeout, inbox):
        if self.lock:
            w = self.lock.worker
            last = self.last_seen[w]
            # A packet on an uninterrupted channel renews even a one-tick
            # lease. After a gap, an expired owner must enter a new auction.
            if tick >= last + timeout and not (w in inbox and last == tick - 1):
                self.lock = None

    def observe(self, tick, grid, pos, inbox, timeout):
        self.missing = self.request_memory(tick, inbox)
        queued = inbox.get(self.next_worker)
        if tick >= self.next_expires or (queued and queued[1].charge == queued[1].capacity):
            self.next_worker = None
        self.expire_lock(tick, timeout, inbox)
        for w in inbox:
            if self.last_seen.get(w) != tick - 1:
                self.first_seen[w] = tick
            self.last_seen[w] = tick
        if self.lock:
            w = self.lock.worker
            if w in inbox and inbox[w][1].charge == inbox[w][1].capacity:
                self.lock = None
        travel = self.local_travel
        bids = {}
        self.eta = {}
        for w, (spec, state) in inbox.items():
            if state.charge == state.capacity:
                continue
            bid = self.service_bid(grid, pos, spec, state, travel)
            if bid:
                bids[w] = bid
                self.eta[w] = tick + bid.arrival_ticks
        if self.lock and self.lock.worker in inbox and self.lock.worker not in bids:
            w = self.lock.worker
            if self.unroutable_since is None or self.unroutable_since[0] != w:
                self.unroutable_since = (w, tick)
            if tick - self.unroutable_since[1] + 1 >= timeout:
                self.lock = None
        else:
            self.unroutable_since = None
        return bids

    def eligible(self, w, tick, timeout):
        # A single-robot fleet cannot have an unseen peer lease. A temporarily
        # isolated robot in a multi-robot fleet still observes the guard.
        if self.solo:
            return True
        since = self.first_seen[w]
        return (since == 0 or tick - since >= timeout - 1) and self.leases.get(w, (None, -1))[1] <= tick

    def choices(self, tick, grid, pos, inbox, bids, timeout, rate, depth):
        due = [b for w, b in bids.items()
               if self.eligible(w, tick, timeout)
               and service_due(*inbox[w], b, rate)]
        return ranked_offers(grid, self.params, self.id, pos, inbox, due, rate, depth,
                             preferred=self.next_worker)

    def safe_to_divert(self, inbox, bids):
        if not self.lock:
            return True
        w = self.lock.worker
        if w not in bids:
            return False
        spec, state = inbox[w]
        bid = bids[w]
        return (2 * state.charge >= state.capacity and bid.can_defer
                and steps_remaining(spec, state) > bid.arrival_ticks + 2)

    def _order_cost(self, guide, pos, first, second, weights, rate):
        """Weighted cost of serving `first` then `second`, estimated on the static map."""
        (spec1, state1), (spec2, state2) = first, second
        bid1 = make_bid(guide, self.params, self.id, spec1, state1, guide.distance_field(pos))
        if bid1 is None:
            return None
        refill = -(-(state1.capacity - forecast(spec1, state1, bid1.arrival_ticks).charge) // rate)
        finish = bid1.arrival_ticks + refill
        bid2 = make_bid(guide, self.params, self.id, spec2, forecast(spec2, state2, finish),
                        guide.distance_field(bid1.meeting_cell))
        if bid2 is None:
            return None
        wait1 = state1.depleted_wait + max(0, bid1.arrival_ticks - steps_remaining(spec1, state1))
        wait2 = state2.depleted_wait + max(0, finish + bid2.arrival_ticks - steps_remaining(spec2, state2))
        travel = bid1.arrival_ticks + bid2.arrival_ticks
        return (self.params.scout_max_wait_weight * max(wait1, wait2)
                + weights[0] * wait1 + weights[1] * wait2 + self.params.u2 * travel)

    def worth_leaving(self, grid, pos, inbox, search, rate):
        """Leave the locked worker for an out-of-contact stranded one only if that order is cheaper."""
        if grid.static_map is None:
            return False
        own, lost = inbox[self.lock.worker], self.missing[search[0]]
        lam = self.params.scout_lost_weight
        stay = self._order_cost(grid.static_map, pos, own, lost, (1.0, lam), rate)
        go = self._order_cost(grid.static_map, pos, lost, own, (lam, 1.0), rate)
        return go is not None and (stay is None or go < stay)

    def scout(self, tick, grid, pos, worker=None):
        """Use a past packet to regain contact. A scout carries no service claim."""
        candidates = [(w, spec, state) for w, (spec, state) in self.missing.items()
                      if (worker is None or worker == w) and self.leases.get(w, (None, -1))[1] <= tick
                      and (worker == w or state.charge < state.next_step_cost)]
        candidates.sort(key=lambda x: (-x[2].depleted_wait, x[0] != self.next_worker,
                                       cheb(pos, x[2].position), x[0]))
        for w, spec, state in candidates:
            waypoint = self.rescue_waypoint(grid, pos, spec, state)
            if waypoint is not None:
                return w, waypoint, state.depleted_wait
        return None


def contest(offers, limit, *, ranked=False):
    """Each endpoint proposes its best remaining option and hears its request's winner."""
    winners = {}
    taken = set()
    ordered = offers if ranked else {r: sorted(choices, key=worker_priority) for r, choices in offers.items()}
    for _ in range(limit):
        packets = defaultdict(list)
        for r, choices in ordered.items():
            if r in winners:
                continue
            best = next((bid for bid in choices if bid.worker not in taken), None)
            if best:
                packets[best.worker].append(best)
        if not packets:
            break
        for worker, bids in packets.items():
            winner = min(bids, key=bid_priority)
            winners[winner.recharger] = winner
            taken.add(worker)
    return winners


def bundles(targets, candidates, rate, depth, limit, positions, radius, swap_limit):
    """Build one bundle slot at a time. Neighbors can exchange tentative slots."""
    sequences = {r: [] for r in targets}
    tails = {r: (b, 0, positions[r]) for r, b in targets.items()}
    used = {b.worker for b in targets.values()}
    swaps = []
    for _ in range(depth - 1):
        options = {}
        for r, (previous, elapsed, start) in tails.items():
            grid, params, inbox = candidates[r]
            options[r] = {bid.worker: (bid, finish, origin)
                          for bid, finish, origin in marginal_bids(grid, params, inbox, start,
                                                                   previous, elapsed, rate, used)}
        winners = contest({r: [entry[0] for entry in choices.values()]
                           for r, choices in options.items()}, limit)
        if not winners:
            break
        for _ in range(swap_limit):
            changed = False
            for r in sorted(winners):
                for s in sorted(winners):
                    if r >= s or cheb(positions[r], positions[s]) > radius:
                        continue
                    a, b = winners[r], winners[s]
                    if b.worker not in options[r] or a.worker not in options[s]:
                        continue
                    x, y = options[r][b.worker][0], options[s][a.worker][0]
                    if x.score + y.score < a.score + b.score - candidates[r][1].eps:
                        winners[r], winners[s] = x, y
                        swaps.append((r, s, a.worker, b.worker))
                        changed = True
            if not changed:
                break
        tails = {}
        for r, bid in winners.items():
            sequences[r].append(bid)
            tails[r] = options[r][bid.worker]
            used.add(bid.worker)
    return sequences, swaps
