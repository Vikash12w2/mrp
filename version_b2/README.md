# B2 online recharger simulation

Run from the directory containing the `mrp` package.

```console
python -m mrp.version_b2 --steps 24
python -m mrp.version_b2 --input mrp/examples --steps 20 --trace
```

B1's G2 optimizer supplies initial ownership. Each tick a worker broadcasts its
timestamp, ID, position, loop phase, remaining charge, capacity and next-edge
cost. The controller knows the fixed loops and uses the reported phase and
energy to predict where each worker can be intercepted or will stop. Runtime
energy consumption follows loop edges. Waiting uses zero energy.

Each recharger scores reachable meeting cells by predicted waiting, primitive
travel steps and earliness using the existing score weights. A recharger bids
on its own workers and on boundary workers currently inside its B1 planning
box. An available recharger ranks requests using their remaining affordable
moves, time to intercept and accumulated depleted wait. With two-stop lookahead,
it checks both orders of its most urgent pair against the workers' deadlines.
Contested requests use the rechargers' cost bids. A small top-up can wait when
the worker has a later reachable meeting and enough energy to get there.
Each available recharger locks one available worker. The recharger keeps the
lock through service until a full-charge report, recharger removal or worker
heartbeat expiry. Fresh telemetry updates the meeting point each tick. Workers
only publish state and execute movement or charging.

Each recharger locks its first target, predicts its finish time and saves a tentative next worker. The next dispatch revalidates that preference against current reports. The default bundle depth is two. Use `--bundle-depth 1` for single-target dispatch. It reserves two swept
primitive steps in priority order and replans each tick. Unassigned workers
can reach bidders directly or via bounded worker relays.

Runtime G2 regrouping runs after a detected failure or rejoin. A rejoin before
the heartbeat timeout is not announced, since nobody noticed the outage. If a
regrouping solve does not finish, workers still assigned to a failed recharger
trigger a retry after a backoff (20 ticks after an UNKNOWN result). At service
arrival, an unassigned depleted worker and an idle recharger can also trigger a check.
For assigned workers, B2 compares one-worker transfers at service boundaries, even
when both rechargers are busy. A transfer must increase projected reachability or
save at least two worker-ticks of projected waiting while preserving or reducing
the worst projected wait. The result records proposal and adoption ticks. Endpoints adopt a new
assignment once both have been idle or reached a service boundary. An active
service lock protects its worker through charging.

Both online simulators accept repeatable events, for example
--event fail:recharger:1@5 --event join:recharger:1@12. Event times start
at zero. A join resumes a configured robot at its stopped cell. The default
timeout is three silent ticks. Trace output includes the next two reserved
sweeps. The transport and motion model run in synchronous simulation ticks.
