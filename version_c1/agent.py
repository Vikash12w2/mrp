"""C1 recharger agents. Each instance owns only its local state."""
from collections import Counter
from ..online_navigation import LocalNavigation, LocalGrid
from ..version_b2.controller import Bid, forecast, ranked_offers, service_due, steps_remaining, worker_priority


class Recharger(LocalNavigation):
    def __init__(self, rid, params):
        self.id = rid
        self.params = params
        self.members = set()
        self.lock = None
        self.claims = {}
        self.visits = Counter()
        self.preferred = None
        self.search = None
        self.pending = {}

    def offers(self, grid, pos, inbox, tick):
        remembered = self.request_memory(tick, inbox)
        self.pending = {w: item for w, item in remembered.items() if self.claims.get(w) == self.id}
        if self.preferred not in self.pending and self.preferred not in inbox:
            self.preferred = None
        self.search = None
        offers = {w: bid for w, (spec, state) in inbox.items()
                  if (bid := self.service_bid(grid, pos, spec, state, self.local_travel))}
        # Every active lease must be renewed over this worker's current radio path.
        # A disconnected former owner may search, but can no longer claim or charge.
        self.members.intersection_update(offers)
        if self.lock:
            w = self.lock.worker
            if w not in self.members or inbox[w][1].charge == inbox[w][1].capacity:
                self.lock = None
        return offers

    def select(self, offers, replies, inbox, *, grid=None, pos=None, rate=None, depth=1):
        self.members.difference_update(offers)
        candidates = []
        for wid, bid in offers.items():
            owner = min(replies[wid])[2]
            self.claims[wid] = owner
            if owner == self.id:
                self.members.add(wid)
                spec, state = inbox[wid]
                if state.charge < state.capacity and (grid is None or service_due(spec, state, bid, rate)):
                    candidates.append(bid)
            elif self.preferred == wid:
                self.preferred = None
        if self.lock and self.lock.worker not in self.members:
            self.lock = None
        if self.lock:
            self.lock = offers[self.lock.worker]
            return self.lock
        if grid is None:
            ordered = sorted(candidates, key=worker_priority)
        else:
            ordered = ranked_offers(grid, self.params, self.id, pos,
                                    {w: inbox[w] for w in self.members}, candidates,
                                    rate, depth, preferred=self.preferred)
            # Search for the last known owner's missing requests only. A
            # remembered request competes with fresh work, but has no service lease.
            search = []
            for w, (spec, state) in self.pending.items():
                remaining = steps_remaining(spec, state)
                if remaining is None:
                    continue
                slack = remaining - state.depleted_wait
                search.append((slack, w != self.preferred, w))
            for slack, _, w in sorted(search):
                if ordered and (slack, w != self.preferred) >= (
                        ordered[0].dispatch_slack, ordered[0].worker != self.preferred):
                    break
                waypoint = self.rescue_waypoint(grid, pos, *self.pending[w])
                if waypoint is not None and waypoint != pos:
                    self.search = Bid(0, self.id, w, waypoint, dispatch_slack=slack)
                    return None
        if ordered:
            self.lock = ordered[0]
            if self.preferred == self.lock.worker:
                self.preferred = None
        return offers.get(self.lock.worker) if self.lock else None

    @property
    def hold_position(self):
        return bool(self.members)


def transfer_overdue(agents, targets, bids, packets, inboxes, rate):
    """An occupied owner offers its overdue worker to idle bidders on the same radio path."""
    owners = {w: min(replies)[2] for w, replies in packets.items()}
    available = {}
    for r, current in targets.items():
        spec, state = inboxes[r][current.worker]
        arrival = current.arrival_ticks or 0
        arrival_charge = forecast(spec, state, arrival).charge
        available[r] = arrival + (state.capacity - arrival_charge + rate - 1) // rate
    choices = {}
    for r, agent in agents.items():
        if r in targets or agent.search:
            continue
        choices[r] = [
            bid for w, bid in bids[r].items()
            if owners[w] in targets and targets[owners[w]].worker != w
            and bid.dispatch_slack <= 0 and service_due(*inboxes[r][w], bid, rate)
            and (bid.arrival_ticks or 0) <= max(available[owners[w]], bids[owners[w]][w].arrival_ticks or 0)
        ]
    # A helper can offer to take one job per round. An owner accepts a
    # single helper; losing bidders can try another outstanding request.
    transferred = set()
    while choices:
        proposals = {}
        for r, options in choices.items():
            choice = min((b for b in options if b.worker not in transferred), key=worker_priority, default=None)
            if choice:
                proposals.setdefault(choice.worker, []).append(choice)
        if not proposals:
            break
        for w, options in proposals.items():
            bid = min(options, key=lambda b: (b.score, b.recharger))
            r, owner = bid.recharger, owners[w]
            agents[owner].members.remove(w)
            if agents[owner].preferred == w:
                agents[owner].preferred = None
            agents[r].members.add(w)
            agents[r].lock = targets[r] = bid
            for _, _, listener in packets[w]:
                agents[listener].claims[w] = r
            transferred.add(w)
            del choices[r]
            yield w, owner, r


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
