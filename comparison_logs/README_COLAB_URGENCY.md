# Run the B2, C1, and C2 revisit benchmarks in Colab

## Upload to Drive

Copy the updated project to `MyDrive/mrp`, including the top-level online helpers, the three version directories, `examples/`, `analysis_results/three_versions/all_runs.csv`, and the original six batch manifests under `comparison_logs/version_a_b1_parallel/`. These notebooks write the revised policy to a fresh output directory. The previous urgency results remain available for comparison in `online_urgency_v1_200ticks`.

## Run everything in one Colab notebook

Open [the single Colab notebook](online_urgency_colab.ipynb), or paste the following two cells into a Python Colab notebook.

```python
from google.colab import drive
drive.mount('/content/drive')
%pip -q install z3-solver
```

Then run this cell. It runs all 84 B2, C1, and C2 jobs at 200 ticks each, streams job progress, and merges the results at the end.

```python
from pathlib import Path
import subprocess
import sys

repo = Path('/content/drive/MyDrive/mrp')
output = repo.parent / 'mrp_backup/online_revisit_v2_200ticks'
args = [
    sys.executable, '-u', str(repo / 'comparison_logs/run_online_matched.py'),
    '--ticks', '200', '--output', str(output)
]
print(f'Starting benchmark. Results go to {output}', flush=True)
with subprocess.Popen(
    args, cwd=repo.parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, bufsize=1,
) as proc:
    try:
        for line in proc.stdout:
            print(line, end='', flush=True)
        code = proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait()
        raise
    if code:
        raise subprocess.CalledProcessError(code, args)
```

If Colab disconnects, run both cells again with the same output path. The runner resumes from completed jobs. The output folder contains the combined CSV, summary, per-job logs, and full tick traces. Centralized, A, and B1 results come from the saved comparison CSV.

## Run the six batches

[Batch 01](online_urgency_colab/batch01.ipynb) | [Batch 02](online_urgency_colab/batch02.ipynb) | [Batch 03](online_urgency_colab/batch03.ipynb) | [Batch 04](online_urgency_colab/batch04.ipynb) | [Batch 05](online_urgency_colab/batch05.ipynb) | [Batch 06](online_urgency_colab/batch06.ipynb)

Open each notebook in a separate Colab session and run its cells. Each notebook is already assigned the matching batch from the original A/B1 split and runs B2, C1, and C2 for 200 ticks per job. Across the six notebooks there are 84 jobs on 28 layouts. If a session disconnects, rerun its notebook to resume from completed job files.

## Merge after all batches finish

Run [merge.ipynb](online_urgency_colab/merge.ipynb) once the six batch notebooks have finished. It reads the saved runs and produces `comparison.csv` and `SUMMARY.md` in `MyDrive/mrp_backup/online_revisit_v2_200ticks/`. Each batch also writes its own `comparison.csv` inside its batch directory. Historical centralized, A, and B1 results come from the archived comparison CSV.

Each batch directory contains a per-job log and a result JSON. The log captures simulator output, completion metrics, and tracebacks for failed jobs. The JSON contains the full tick trace with worker positions, charge, bids and urgency, targets, locks, charging, and swept-cell reservations. It also records each worker's first charge and total ticks spent waiting for charge.

The summary and CSV report total depleted worker-ticks and the longest uninterrupted depleted wait. The CSV also includes depleted worker-ticks after first service. The JSON records each worker's longest streak. B2 records proposed and adopted load transfers. C1 and C2 keep the manifest planning radius fixed (6 on base layouts, 8 on follow-ups). They use the static obstacle map for distance estimates, select waypoints within their local radius, and can search from a past radio report. Charging requires a fresh report and adjacency.

## Compare recovery separately

For an optional second comparison on the same layouts, use the same setup and streaming cell. Set `output = repo.parent / 'mrp_backup/online_revisit_v2_200ticks_recovery'` before creating `args`, and add `args.extend(['--scenario', 'recovery'])` before launching the subprocess. For a split run, make both changes in each batch and in the merge notebook. The normal run needs neither change.

The recovery scenario stops recharger 1 on tick 40, returns it on tick 60, stops worker 1 on tick 100, and returns it on tick 120. Compare it to the normal run of the same online method and layout. Offline workers contribute to `offline_ticks` and the elapsed-time efficiency denominator. Their outage interrupts a depleted-wait streak. Historical centralized, A and B1 columns describe their original runs.

New B2 jobs print each grouping attempt and use a 10-second Z3 budget per solve. If runtime regrouping times out, B2 keeps dispatching with the existing assignment and records the attempt in JSON. If startup grouping times out, rerun with a larger budget by adding `--b2-grouping-timeout-ms` and a value such as `30000` to the runner arguments. Saved jobs are reused, so a resumed comparison can contain B2 runs with different grouping budgets. New results record the budget used.
