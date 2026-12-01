from dataclasses import dataclass, field, replace
from functools import lru_cache

from .model import Cell, cheb
from .version_b1.geometry import distances, neighbors
from .version_b2.controller import Bid, forecast, make_bid, steps_remaining
from .version_b2.simulation import next_move


class StaticMapGuidance:
    """Static primitive distances. No robot positions, assignments, or reservations."""
    def __init__(self, xmax, ymax, prims, obstacles):
        self.xmax, self.ymax = xmax, ymax
        self.prims, self.obstacles = prims, frozenset(obstacles)
        self.distance_field = lru_cache(maxsize=32)(self._distance_field)

    def free(self, cell):
        x, y = cell
        return 0 <= x <= self.xmax and 0 <= y <= self.ymax and cell not in self.obstacles

    def _distance_field(self, cell, reverse=False):
        return distances(self, [cell], reverse=reverse)


@dataclass(frozen=True)
class LocalGrid:
    xmax: int
    ymax: int
    prims: tuple
    visible_free: frozenset
    static_map: StaticMapGuidance | None = field(default=None, compare=False)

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


def bid_priority(bid):
    return bid.score, bid.recharger, bid.worker


class LocalNavigation:
    def sense(self, grid, pos, occupied):
        self.position = pos
        self.grid = grid
        self.local_grid = replace(grid, visible_free=grid.visible_free - (occupied - {pos}))
        self.local_travel = distances(self.local_grid, [pos])
        self.live_reports = {}

    def request_memory(self, tick, inbox):
        if not hasattr(self, 'last_reports'):
            self.last_reports = {}
        for wid, (spec, state) in inbox.items():
            if state.charge == state.capacity or not any(spec.req):
                self.last_reports.pop(wid, None)
            else:
                self.last_reports[wid] = spec, state
        missing = {}
        for wid, (spec, state) in list(self.last_reports.items()):
            if wid in inbox:
                continue
            age = tick - state.tick
            # A search may outlast the ownership lease. Both have finite lifetimes.
            grace = max(self.grid.xmax + self.grid.ymax, 2*self.params.R_s)
            prediction = forecast(spec, state, age)
            if (age > steps_remaining(spec, state) + grace
                    or cheb(self.position, prediction.position) <= self.params.R_s):
                del self.last_reports[wid]
            else:
                missing[wid] = spec, prediction
        return missing

    def _waypoint(self, grid, pos, goal):
        if goal in self.local_travel:
            return goal if goal != pos else None
        if grid.static_map is None:
            return None
        remaining = grid.static_map.distance_field(goal, reverse=True)
        # Only locally reachable cells and sweeps may enter a movement plan.
        options = [c for c in self.local_travel if c in remaining and c != pos]
        if not options:
            return None
        waypoint = min(options, key=lambda c: (remaining[c], self.local_travel[c], self.visits[c], c))
        return waypoint if remaining[waypoint] < remaining.get(pos, float('inf')) else None

    def rescue_waypoint(self, grid, pos, spec, state):
        if grid.static_map is None:
            return None
        bid = make_bid(grid.static_map, self.params, self.id, spec, state,
                       grid.static_map.distance_field(pos))
        return self._waypoint(grid, pos, bid.meeting_cell) if bid else None

    def service_bid(self, grid, pos, spec, state, travel):
        self.live_reports[spec.id] = spec, state
        confirmed = make_bid(self.local_grid, self.params, self.id, spec, state, self.local_travel)
        if confirmed or not any(spec.req) or grid.static_map is None:
            return confirmed
        distance = grid.static_map.distance_field(pos)
        estimate = make_bid(grid.static_map, self.params, self.id, spec, state, distance)
        if estimate:
            waypoint = self._waypoint(grid, pos, estimate.meeting_cell)
            if waypoint is not None:
                return ApproachBid(estimate.score, self.id, spec.id, None, waypoint,
                                   estimate.meeting_cell, distance[estimate.meeting_cell],
                                   dispatch_slack=estimate.dispatch_slack, arrival_ticks=estimate.arrival_ticks)
        return None

    def move(self, grid, pos, bid, charging, occupied, desired):
        self.visits[pos] += 1
        self.motion_goal = bid.navigation_goal if bid else None
        if charging:
            return pos, {pos}
        if bid:
            dest, sweep = next_move(grid, pos, bid.navigation_goal, occupied)
            if (dest == pos and pos != bid.navigation_goal and bid.worker in self.live_reports):
                # Earlier reservation slots may have closed the original docking route.
                clear = replace(grid, visible_free=grid.visible_free - occupied)
                spec, state = self.live_reports[bid.worker]
                alternate = make_bid(clear, self.params, self.id, spec, state, distances(clear, [pos]))
                if alternate:
                    self.motion_goal = alternate.meeting_cell
                    dest, sweep = next_move(clear, pos, alternate.meeting_cell, set())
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
