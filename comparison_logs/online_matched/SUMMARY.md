# Matched online recharger comparison

The three online methods ran once on every layout in the six archived parallel A/B1 batches. The runner reused the saved centralized, A and B1 observations. The 22 base cases and six alternate-anchor layouts are summarized separately.

All inputs use requested T=8, collisions enabled, full initial charge, the original loops and saved A/B1 anchors. The A manifest supplies the radio radius (6 base, 8 follow-up). Online runs use default bundle depth 2 and relay limit 2 with no injected failures. The follow-ups reference the centralized result for the same map and workload. They are not additional centralized observations.

Each online run records its first eight ticks and a second measurement through the saved centralized extended horizon M. The table below uses M. Each case has equal weight. Hard efficiency counts moving worker-ticks and soft efficiency counts moving or charging worker-ticks. Full service here means every worker received energy at least once by M. Initial charge and the finite window affect that measure.

| Layouts | Online method | All workers charged | Mean hard % | Mean soft % | Swept-cell conflicts | Median simulation seconds |
|---|---|---:|---:|---:|---:|---:|
| base | B2 | 15/22 | 77.39 | 96.99 | 0 | 1.277 |
| base | C1 | 12/22 | 76.36 | 96.10 | 0 | 0.289 |
| base | C2 | 13/22 | 79.36 | 95.33 | 0 | 0.277 |
| follow | B2 | 1/6 | 81.71 | 94.47 | 0 | 1.752 |
| follow | C1 | 1/6 | 81.51 | 92.57 | 0 | 0.647 |
| follow | C2 | 0/6 | 80.86 | 90.02 | 0 | 0.831 |

## Reading the six-method matrix

In comparison.csv each row is one layout. The Centralized, A and B1 columns preserve historical coverage, executable screening, horizons, efficiency, primitive cost, conflicts and wall time. The online columns record observed service, worker actions, recharger primitive cost and executed sweep intersections (recharger/recharger and recharger/worker). Columns containing _T_ use the requested horizon. Source columns identify the underlying run records.

Offline efficiencies describe planned cycles, including the cost of closing them. Online simulations begin fully charged and can end at any position or energy. Matching the numerical horizon does not enforce the offline terminal conditions. Offline primitive totals can span different group periods and M-indexed schedules contain M-1 transitions. Online primitive totals include every executed tick. Historical offline planning time and local online simulation time measure different work. Online observations do not establish repeatability or deployment readiness.

Reproduce from the repository directory with `python comparison_logs/run_online_matched.py`. Add `--batch 1` through `--batch 6` to run a single batch.
