from collections import deque
from dataclasses import dataclass, field

from .model import Cell
from .version_b1.geometry import neighbors
from .version_b2.controller import Bid, make_bid
from .version_b2.simulation import next_move


@dataclass(frozen=True)
class LocalGrid:
    xmax: int
    ymax: int
    prims: tuple
    visible_free: frozenset

    def free(self, cell):
        return cell in self.visible_free


@dataclass(frozen=True)
class ApproachBid(Bid):
    # No charging cell is confirmed until the whole intercept is locally reachable.
    meeting_cell: Cell | None
    approach_waypoint: Cell = field(compare=False)
    estimated_meeting_cell: Cell = field(compare=False)
    estimated_travel: int = field(compare=False)

    @property
    def navigation_goal(self):
        return self.approach_waypoint

@dataclass
class EstimatedGrid:
    xmax: int
    ymax: int
    prims: tuple
    blocked: set

    def free(self, cell):
        x, y = cell
        return 0 <= x <= self.xmax and 0 <= y <= self.ymax and cell not in self.blocked


def bid_priority(bid):
    return bid.score, bid.recharger, bid.worker


class LocalNavigation:
    def sense(self, grid, pos, occupied):
        radius = self.params.R_s
        for x in range(max(0, pos[0]-radius), min(grid.xmax, pos[0]+radius)+1):
            for y in range(max(0, pos[1]-radius), min(grid.ymax, pos[1]+radius)+1):
                if not grid.free((x, y)):
                    self.obstacles.add((x, y))
        self.estimated_grid = EstimatedGrid(grid.xmax, grid.ymax, grid.prims,
                                            self.obstacles | ((occupied & grid.visible_free) - {pos}))
        self.estimated_routes = None

    def service_bid(self, grid, pos, spec, state, travel):
        confirmed = make_bid(grid, self.params, self.id, spec, state, travel)
        if confirmed or not any(spec.req):
            return confirmed
        # Search an optimistic map once per snapshot. Each destination carries
        # the last executable cell before the path first leaves local sensing.
        if self.estimated_routes is None:
            distance, prefix = {pos: 0}, {pos: pos}
            queue = deque([pos])
            while queue:
                cell = queue.popleft()
                for dest, sweep in neighbors(self.estimated_grid, cell):
                    if dest in distance:
                        continue
                    distance[dest] = distance[cell] + 1
                    prefix[dest] = dest if prefix[cell] == cell and sweep <= grid.visible_free else prefix[cell]
                    queue.append(dest)
            self.estimated_routes = distance, prefix
        distance, prefix = self.estimated_routes
        estimate = make_bid(self.estimated_grid, self.params, self.id, spec, state, distance)
        if estimate and prefix[estimate.meeting_cell] != pos:
            return ApproachBid(estimate.score, self.id, spec.id, None, prefix[estimate.meeting_cell],
                               estimate.meeting_cell, distance[estimate.meeting_cell])
        return None

    def move(self, grid, pos, bid, charging, occupied, desired):
        self.visits[pos] += 1
        if charging:
            return pos, {pos}
        if bid:
            dest, sweep = next_move(grid, pos, bid.navigation_goal, occupied)
            if dest != pos or pos not in desired:
                return dest, sweep
        elif self.hold_position and pos not in desired:
            return pos, {pos}
        options = [(self.visits[c], c, sweep) for c, sweep in neighbors(grid, pos)
                   if not sweep & occupied and c not in desired]
        if options:
            _, dest, sweep = min(options, key=lambda item: item[:2])
            return dest, sweep
        return pos, {pos}
