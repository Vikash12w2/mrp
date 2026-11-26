"""C1 recharger agents. Each instance owns only its local state."""
from collections import Counter
from ..version_b1.geometry import distances


from ..online_navigation import LocalNavigation, LocalGrid, bid_priority


class Recharger(LocalNavigation):
    def __init__(self, rid, params):
        self.id = rid
        self.params = params
        self.members = set()
        self.lock = None
        self.listen_since = {}
        self.claims = {}
        self.last_seen = {}
        self.obstacles = set()
        self.visits = Counter()

    def offers(self, grid, pos, inbox, tick):
        travel = distances(grid, [pos])
        offers = {}
        for wid in inbox:
            if self.last_seen.get(wid) != tick - 1:
                self.listen_since[wid] = tick
        self.last_seen.update(dict.fromkeys(inbox, tick))
        timeout = self.params.hb_period * self.params.k_missed
        self.members = {w for w in self.members if tick - self.last_seen[w] < timeout}
        if self.lock and (self.lock.worker not in self.members or (self.lock.worker in inbox and
                          inbox[self.lock.worker][1].charge == inbox[self.lock.worker][1].capacity)):
            self.lock = None
        for wid, (spec, state) in inbox.items():
            # A newly connected bidder waits out any unseen incumbent lease.
            since = self.listen_since[wid]
            if since and tick - since < timeout - 1 and wid not in self.members:
                continue
            bid = self.service_bid(grid, pos, spec, state, travel)
            if bid:
                # Preserve a service lock. Preserve other membership unless a
                # service completes and the owner opens that coalition to bids.
                offers[wid] = bid
        return offers

    def select(self, offers, replies, inbox):
        self.members.difference_update(offers)
        candidates = []
        for wid, bid in offers.items():
            if min(replies[wid])[2] == self.id:
                self.members.add(wid)
                if inbox[wid][1].charge < inbox[wid][1].capacity:
                    candidates.append(bid)
        if self.lock and self.lock.worker not in self.members:
            self.lock = None
        if not self.lock and candidates:
            self.lock = min(candidates, key=bid_priority)
        return offers.get(self.lock.worker) if self.lock else None

    @property
    def hold_position(self):
        return bool(self.members)


def rebalance(left, right, left_bids, right_bids):
    """Accept the best strictly improving bilateral transfer or exchange."""
    offers = [left_bids, right_bids]
    members = [left.members, right.members]
    movable = []
    for agent in (left, right):
        locked = {agent.lock.worker} if agent.lock else set()
        movable.append(sorted((agent.members & left_bids.keys() & right_bids.keys()) - locked))
    best_gain, best = left.params.eps, None
    for a in [None] + movable[0]:
        for b in [None] + movable[1]:
            gain = sum(offers[i][w].score - offers[1-i][w].score
                       for i, w in enumerate((a, b)) if w is not None)
            if gain > best_gain:
                best_gain, best = gain, (a, b)
    if best:
        for i, wid in enumerate(best):
            if wid is not None:
                members[i].remove(wid)
                members[1-i].add(wid)
    return best
