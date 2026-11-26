"""Coalition-free recharger agents and bounded synchronous request auctions."""
from collections import Counter, defaultdict

from ..model import cheb
from ..online_navigation import LocalNavigation, bid_priority
from ..version_b1.geometry import distances
from ..version_b2.controller import marginal_bids


class Recharger(LocalNavigation):
    def __init__(self, rid, params):
        self.id = rid
        self.params = params
        self.obstacles = set()
        self.visits = Counter()
        self.lock = None
        self.expected_arrival = None
        self.eta = {}
        self.last_seen = {}
        self.first_seen = {}
        self.leases = {}

    @property
    def hold_position(self):
        return self.lock is not None

    def observe(self, tick, grid, pos, inbox, timeout):
        if self.lock:
            w = self.lock.worker
            missed = tick - self.last_seen[w] - int(w in inbox)
            if missed >= timeout:
                self.lock = None
        for w in inbox:
            if self.last_seen.get(w) != tick - 1:
                self.first_seen[w] = tick
            self.last_seen[w] = tick
        if self.lock:
            w = self.lock.worker
            if w in inbox and inbox[w][1].charge == inbox[w][1].capacity:
                self.lock = None
        travel = distances(grid, [pos])
        bids = {}
        self.eta = {}
        for w, (spec, state) in inbox.items():
            if state.charge == state.capacity:
                continue
            bid = self.service_bid(grid, pos, spec, state, travel)
            if bid:
                bids[w] = bid
                self.eta[w] = tick + (travel[bid.meeting_cell] if bid.meeting_cell is not None else bid.estimated_travel)
        return bids

    def eligible(self, w, tick, timeout):
        # Listen through any unseen lock lease after entering a radio domain.
        since = self.first_seen[w]
        return (since == 0 or tick - since >= timeout - 1) and self.leases.get(w, -1) <= tick


def contest(offers, limit):
    """Each endpoint proposes its best remaining option and hears its request's winner."""
    winners = {}
    taken = set()
    for _ in range(limit):
        packets = defaultdict(list)
        for r, choices in offers.items():
            if r in winners:
                continue
            best = min((bid for bid in choices if bid.worker not in taken), key=bid_priority, default=None)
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
