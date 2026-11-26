"""Scheduled robot outages in synchronous online simulations.

A join resumes the configured robot at its stopped cell. A failure at tick zero
also supports initially absent robots. Stopped robots remain physical obstacles.
"""
from collections import defaultdict


class RobotEvents:
    def __init__(self, events, workers, rechargers, timeout):
        self.schedule = defaultdict(list)
        self.down = {}
        self.timeout = timeout
        if timeout < 1:
            raise ValueError('heartbeat timeout must be positive')
        ids = {'worker': set(workers), 'recharger': set(rechargers)}
        for tick, action, kind, robot in events:
            if tick < 0 or action not in ('fail', 'join') or robot not in ids.get(kind, ()):
                raise ValueError('invalid robot event')
            self.schedule[tick].append((action, kind, robot))

    def advance(self, tick):
        changes = []
        for action, kind, robot in self.schedule[tick]:
            key = kind, robot
            if action == 'fail' and key not in self.down:
                self.down[key] = tick
            elif action == 'join' and key in self.down:
                del self.down[key]
                changes.append((tick, action, kind, robot))
        for (kind, robot), since in self.down.items():
            if tick == since + self.timeout - 1:
                changes.append((tick, 'timeout', kind, robot))
        return changes

    def alive(self, kind, robot):
        return (kind, robot) not in self.down
