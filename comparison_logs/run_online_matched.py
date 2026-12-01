"""Run B2/C1/C2 on the six archived three-version batches, reusing offline controls."""
import argparse
import csv
import json
import sys
import time
import traceback
from contextlib import redirect_stderr, redirect_stdout
from statistics import mean, median
from dataclasses import asdict, replace
from itertools import combinations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
from mrp.benchmark import tiled
from mrp.model import load_instance, worker_edge_cells
from mrp.params import Params
from mrp.version_b2 import run_b2
from mrp.version_c1 import run_c1
from mrp.version_c2 import run_c2

SUITE = ROOT / 'comparison_logs/version_a_b1_parallel'
POLICY = 'revisit_v2'
OUTPUT = ROOT / 'comparison_logs/online_revisit_v2_200ticks'
METHODS = {'B2': run_b2, 'C1': run_c1, 'C2': run_c2}


def key(row):
    return tuple(str(row[k]) for k in ('dataset', 'grid', 'workers', 'rechargers', 'T'))


def service_history(inst, trace):
    first = dict.fromkeys(w.id for w in inst.workers)
    total = dict.fromkeys(first, 0)
    streak = dict.fromkeys(first, 0)
    longest = dict.fromkeys(first, 0)
    after_first = offline = 0
    for tick in trace:
        reports = {b['worker_id']: b for b in tick['broadcasts']}
        for w in first:
            state = reports.get(w)
            if w in tick['charging'] and first[w] is None:
                first[w] = tick['tick']
            depleted = state is not None and w not in tick['charging'] and state['charge'] < state['next_step_cost']
            streak[w] = streak[w] + 1 if depleted else 0
            longest[w] = max(longest[w], streak[w])
            total[w] += depleted
            after_first += depleted and first[w] is not None
            offline += state is None
    return first, total, longest, after_first, offline


def metrics(inst, anchors, trace):
    phases = dict.fromkeys((w.id for w in inst.workers), 0)
    positions = anchors.copy()
    served = set()
    moving = charging = conflicts = 0
    cost = 0.0
    for tick in trace:
        workers = []
        for w in inst.workers:
            old = phases[w.id]
            new = tick['worker_phases'][w.id]
            if new != old:
                assert new == (old + 1) % len(w.loop)
                moving += 1
                workers.append(worker_edge_cells(inst, w, old))
            else:
                workers.append({w.loop[old]})
            phases[w.id] = new
        served.update(tick['charging'])
        charging += len(tick['charging'])
        sweeps = []
        for r, (first, _) in tick['reservations'].items():
            origin = positions[r]
            dest = tick['end_positions'][r]
            sweep = set(first)
            assert all(inst.free(c) for c in sweep)
            relative = {(x-origin[0], y-origin[1]) for x, y in sweep}
            delta = dest[0]-origin[0], dest[1]-origin[1]
            costs = {p.cost for p in inst.prims if (p.dx, p.dy) == delta
                     and set(p.swath) | {(0, 0), delta} == relative}
            if len(costs) != 1:
                raise ValueError(f'ambiguous or missing executed primitive at {origin} -> {dest}')
            cost += costs.pop()
            sweeps.append(sweep)
            positions[r] = dest
        sweeps.extend({positions[r]} for r in positions.keys() - tick['reservations'].keys())
        conflicts += sum(bool(a & b) for a, b in combinations(sweeps, 2))
        conflicts += sum(bool(a & b) for a in sweeps for b in workers)
    total = len(trace) * len(inst.workers)
    _, depleted, longest, after_first, offline = service_history(inst, trace)
    return dict(ticks=len(trace), moving_ticks=moving, charging_ticks=charging,
                waiting_ticks=total-moving-charging-offline, offline_ticks=offline, hard_eff=100*moving/total,
                depleted_worker_ticks=sum(depleted.values()), longest_depleted_wait=max(longest.values()),
                depleted_ticks_after_first_charge=after_first,
                soft_eff=100*(moving+charging)/total, charged_workers=len(served),
                charged_pct=100*len(served)/len(inst.workers), primitive_cost=cost, conflicts=conflicts)


def write_summary(rows, output=OUTPUT, scenario='normal'):
    batches = len({r['batch'] for r in rows})
    lines = [
        '# Matched online recharger comparison', '',
        f'The comparison covers {len(rows)} {"layout" if len(rows) == 1 else "layouts"} '
        f'from {batches} archived parallel A/B1 '
        f'{"batch" if batches == 1 else "batches"}. The runner reused the saved centralized, A and B1 '
        'observations. The table summarizes base layouts and alternate-anchor layouts separately.', '',
        'All inputs use requested T=8, collisions enabled, full initial charge, the original loops '
        'and saved A/B1 anchors. The A manifest supplies the radio radius (6 base, 8 follow-up). '
        'Online runs use bundle depth 2, relay limit 2, and static terrain guidance for C1 and C2. '
        + ('No failures were injected. ' if scenario == 'normal' else
           'Recharger 1 is offline on ticks 40–59 and worker 1 on ticks 100–119. ') +
        'The follow-ups reference the centralized result for the same map and workload. '
        'They are not additional centralized observations.', '',
        'The CSV records the first eight ticks, the saved centralized extended horizon M, and '
        'the full online observation window. The table below uses the full window. Each case has equal weight. '
        'Hard efficiency counts moving worker-ticks and soft efficiency counts moving or charging '
        'worker-ticks. Full service here means every worker received energy at least once within that window. '
        'Initial charge and the finite window affect that measure.', '',
        '| Layouts | Online method | All workers charged | Mean hard % | Mean soft % | '
        'Depleted worker-ticks | Longest depleted wait | Swept-cell conflicts | Median simulation seconds |',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|',
    ]
    for scope in ('base', 'follow'):
        cohort = [r for r in rows if r['case_id'].startswith(scope)]
        if not cohort:
            continue
        for name in METHODS:
            def values(field):
                return [r[f'{name}_{field}'] for r in cohort]
            full = values('charged_pct').count(100)
            lines.append(f'| {scope} | {name} | {full}/{len(cohort)} | {mean(values("hard_eff")):.2f} '
                         f'| {mean(values("soft_eff")):.2f} | {sum(values("depleted_worker_ticks"))} '
                         f'| {max(values("longest_depleted_wait"))} | {sum(values("conflicts"))} '
                         f'| {median(values("wall_s")):.3f} |')
    lines.extend(['', '## Reading the six-method matrix', '',
                  'In comparison.csv each row is one layout. The Centralized, A and B1 columns '
                  'preserve historical coverage, executable screening, horizons, efficiency, '
                  'primitive cost, conflicts and wall time. The online columns record observed '
                  'service, worker actions, recharger primitive cost and executed sweep intersections '
                  '(recharger/recharger and recharger/worker). Columns containing _T_ use the '
                  'requested horizon and columns containing _M_ use the saved centralized horizon. Source columns identify the underlying run records.', '',
                  'Offline efficiencies describe planned cycles, including the cost of closing them. '
                  'Online simulations begin fully charged and can end at any position or energy. '
                  'Matching the numerical horizon does not enforce the offline terminal conditions. '
                  'Offline primitive totals can span different group periods and M-indexed schedules '
                  'contain M-1 transitions. Online primitive totals include every executed tick. '
                  'Historical offline planning time and online simulation time measure different work. '
                  'Online observations do not establish repeatability or deployment readiness.', '',
                  'Reproduce from the repository directory with '
                  '`python comparison_logs/run_online_matched.py`. Add `--batch 1` through '
                  '`--batch 6` to run a single batch.'])
    (output/'SUMMARY.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch', type=int, choices=range(1, 7))
    parser.add_argument('--output', type=Path)
    parser.add_argument('--scenario', choices=('normal', 'recovery'), default='normal')
    parser.add_argument('--merge-only', action='store_true', help='read saved jobs without running simulations')
    parser.add_argument('--ticks', type=int, default=200, help='online observation length, at least the saved centralized horizon')
    parser.add_argument('--b2-grouping-timeout-ms', type=int, default=10000,
                        help='Z3 time budget per B2 grouping solve (default: 10000)')
    args = parser.parse_args()
    if args.output is None:
        args.output = OUTPUT if args.scenario == 'normal' else OUTPUT.with_name(OUTPUT.name + '_recovery')
    if args.scenario == 'recovery' and args.ticks <= 120:
        parser.error('recovery runs must include the return of worker 1 at tick 120')
    events = ([(40, 'fail', 'recharger', 1), (60, 'join', 'recharger', 1),
               (100, 'fail', 'worker', 1), (120, 'join', 'worker', 1)] if args.scenario == 'recovery' else [])
    if args.b2_grouping_timeout_ms < 1:
        parser.error('--b2-grouping-timeout-ms must be positive')
    if args.ticks is not None and args.ticks < 1:
        parser.error('--ticks must be positive')
    with (ROOT/'analysis_results/three_versions/all_runs.csv').open(newline='') as f:
        saved = list(csv.DictReader(f))
    central = {key(r): r for r in saved if r['method'] == 'Centralized'}
    offline = {(r['case_id'], r['method']): r for r in saved if r['case_id']}
    args.output.mkdir(exist_ok=True, parents=True)
    rows = []
    for manifest in sorted(SUITE.glob('batch*/jobs.json')):
        batch = int(manifest.parent.name[-2:])
        if args.batch and args.batch != batch:
            continue
        directory = args.output / manifest.parent.name
        directory.mkdir(exist_ok=True)
        for job in json.loads(manifest.read_text()):
            if job['version'] != 'version_a':
                continue
            source = ROOT/'examples'/job['dataset']
            n = job['workers']
            inst = load_instance(str(source), min(n, len(list(source.glob('rob*_traj.txt')))),
                                 job['rechargers'], job['T'])
            side = job['grid_side']
            inst = replace(tiled(inst, job['tiles'], n), xmax=side-1, ymax=side-1)
            if any(len(w.loop) < 2 for w in inst.workers):
                raise ValueError('phase-based movement audit requires multi-waypoint loops')
            anchors = {int(r): tuple(c) for r, c in job['anchors'].items()}
            case = job['case_id']
            row = dict(case_id=case, batch=batch, policy=POLICY, scenario=args.scenario, dataset=job['dataset'], grid=f'{side}x{side}',
                       workers=n, rechargers=inst.n_rech, T=inst.T, radius=job['planning_radius'],
                       anchors=json.dumps(job['anchors']))
            reference = central[key(row)]
            horizon, = json.loads(reference['horizons'])
            steps = args.ticks if args.ticks is not None else horizon
            if steps < horizon:
                parser.error(f'--ticks must be at least {horizon} for {case}')
            row['observation_ticks'] = steps
            row['centralized_horizon_ticks'] = horizon
            for method, record in [('Centralized', reference), ('A', offline[case, 'A']),
                                   ('B1', offline[case, 'B1'])]:
                for name in ('source', 'coverage', 'hard_eff', 'soft_eff', 'primitive_cost',
                             'conflicts', 'horizons', 'wall_s', 'executable_pass'):
                    row[f'{method}_{name}'] = record[name]
            for name, run in METHODS.items():
                path = directory / f'{case}-{name}.result.json'
                if path.is_file():
                    details = json.loads(path.read_text(encoding='utf-8'))
                    if details.get('policy') != POLICY or details.get('scenario') != args.scenario:
                        raise ValueError(f'Checkpoint from a different policy or scenario: {path}. Choose a fresh output folder.')
                    if details['job'] != job or details['method'] != name or details['metrics']['ticks'] != steps:
                        raise ValueError(f'Checkpoint does not match manifest: {path}')
                    measurements = details['metrics']
                    prefix = details['requested_T_metrics']
                    matched = details.get("centralized_horizon_metrics", measurements)
                    elapsed = details['wall_s']
                elif args.merge_only:
                    raise FileNotFoundError(f'Complete batch {batch} first: {path.name}')
                else:
                    print(f'Batch {batch:02d} {case} {name} starting ({steps} ticks)', flush=True)
                    log_path = directory / f'{case}-{name}.log'
                    start = time.perf_counter()
                    console = sys.stdout
                    with log_path.open('w', encoding='utf-8') as log:
                        def progress(message):
                            print(f'  {case}: {message}', file=console, flush=True)
                            print(message, file=log, flush=True)

                        options = {}
                        if name == 'B2':
                            options = dict(grouping_timeout_ms=args.b2_grouping_timeout_ms, progress=progress)
                        with redirect_stdout(log), redirect_stderr(log):
                            try:
                                print(json.dumps(job), flush=True)
                                params = Params(R_s=row['radius'], seed=0)
                                result = run(inst, anchors, steps, params, trace=True, events=events, **options)
                                if name == 'B2' and result['grouping_status'] != 'OPTIMAL':
                                    raise RuntimeError(f"B2 initial grouping {result['grouping_status']}: {result['reason']}")
                                elapsed = time.perf_counter() - start
                                trace = result.pop('trace')
                                assert len(trace) == steps and steps >= horizon >= inst.T
                                measurements = metrics(inst, anchors, trace)
                                assert measurements['moving_ticks'] == sum(w['moving'] for w in result['workers'].values())
                                assert measurements['charging_ticks'] == sum(w['charging'] for w in result['workers'].values())
                                prefix = metrics(inst, anchors, trace[:inst.T])
                                matched = measurements if steps == horizon else metrics(inst, anchors, trace[:horizon])
                                first_charge_tick, depleted_ticks, longest, _, _ = service_history(inst, trace)
                                details = dict(job=job, method=name, policy=POLICY, scenario=args.scenario,
                                               injected_events=events, wall_s=elapsed, metrics=measurements,
                                               requested_T_metrics=prefix, centralized_horizon_metrics=matched,
                                               first_charge_tick=first_charge_tick, depleted_wait_ticks=depleted_ticks,
                                               longest_depleted_wait_by_worker=longest,
                                               params=asdict(params),
                                               grouping_timeout_ms=options.get('grouping_timeout_ms'), delta_max=inst.delta_max, result=result, trace=trace)
                                temporary = path.with_suffix(".tmp")
                                temporary.write_text(json.dumps(details, separators=(',', ':'))+'\n', encoding='utf-8')
                                temporary.replace(path)
                                print(f'Finished in {elapsed:.2f}s. Metrics: {measurements}')
                                print(f'First charge ticks: {first_charge_tick}')
                                print(f'Ticks spent waiting for charge: {depleted_ticks}')
                            except Exception:
                                traceback.print_exc(file=log)
                                raise
                    print(f'  {name}: {elapsed:.2f}s, {measurements["charged_workers"]}/{n} workers charged',
                          flush=True)
                for field, value in measurements.items():
                    row[f'{name}_{field}'] = value
                row.update({f'{name}_T_{k}': v for k, v in prefix.items()})
                row.update({f'{name}_M_{k}': v for k, v in matched.items()})
                row[f'{name}_wall_s'] = elapsed
                row[f'{name}_source'] = (path.relative_to(ROOT) if path.is_relative_to(ROOT) else path).as_posix()
            rows.append(row)
            print(f'{case} completed', flush=True)
    table = args.output / ('comparison.csv' if args.batch is None else f'batch{args.batch:02d}/comparison.csv')
    with table.open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    if args.batch is None:
        write_summary(rows, args.output, args.scenario)


if __name__ == '__main__':
    main()
