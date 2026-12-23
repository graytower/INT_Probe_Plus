# INT-probe+ for Incremental Replanning with Stationary Probes

In-band network telemetry (INT) allows a probe packet to record queue depth at each hop along its path. Network-wide measurement requires the controller to coordinate multiple probing paths. In practice, probes can often be attached only to a subset of devices, such as top-of-rack (ToR) switches in a data center.

[INT-probe](https://github.com/graytower/INT_Probe/tree/4011939f8d370e51df22167916889809e4230d03) requires both endpoints of every probing path to belong to a predefined set of probe sites. Under this constraint, covering every link exactly once may be infeasible. We therefore allow repeated link traversals and seek a set of probing paths that covers every link with minimum total length. We formulate this problem as an extended multi-depot *k*-Chinese postman problem (MDCPP-set), reduce it to minimum-weight perfect matching, and construct the probing paths by Eulerian trail decomposition.

A link failure or restoration changes the set of links to be covered even when the probes remain stationary. When the degree parity of a non-probe vertex changes, INT-probe reconstructs the metric closure and solves a new matching problem from scratch.

To address this limitation, we propose INT-probe+, an incremental replanning algorithm. INT-probe+ maintains a fixed auxiliary graph in which each link failure or restoration changes at most five edge weights. The controller can therefore reuse the matching solver's state across events. If the incremental optimization attempt exceeds its time budget, the controller performs a fresh exact solve on the same auxiliary graph with all current failures applied.

For a connected, undirected network with unit link costs and a nonempty set of probe sites, INT-probe+ preserves the minimum total path length. The probing paths and their endpoint pairings may change even though the probe sites remain fixed.

This repository accompanies our paper *In-Band Network-Wide Telemetry with Stationary Probes: Optimal Path Planning and Incremental Replanning*. It contains the controller code, input histories, and [measurements](experimental_datasets/) for the incremental replanning experiments in Figs. 21–23 and Table II and III.

## Path planning algorithms

We compare full INT-probe replanning with three INT-probe+ configurations that share the same fixed auxiliary graph.

| Method | How the controller updates the probing paths |
|---|---|
| `original` | Recomputes the INT-probe solution using the original matrix-based shortest-path and matching routines. |
| `cold` | Creates a new matching solver on the fixed auxiliary graph whenever the matching needs to be updated. |
| `warm` | Updates the affected edge weights in the existing solver and resumes the matching computation. |
| `hybrid` | Starts with a warm update. If the budget interrupts the attempt, a new worker solves the current instance from scratch and retains the resulting state for subsequent events. |

The Python runners [size/run.py](size/run.py) and [density/run.py](density/run.py) replay the link events, validate the paths, and summarize the measurements. The C++ implementations are in [size/native](size/native/) and [density/native](density/native/).

- `original_core_coarse.cpp` implements the INT-probe planning algorithm. The baseline extracts Eulerian trails using `fixed_routes()` in the size experiment and `Euler::extract()` in the density experiment.
- In `incremental_adapter.cpp`, `build_fixed()` constructs the auxiliary graph and `decode()` recovers the extra link traversals from the matching.
- [policy_deadline.hpp](common/policy_deadline.hpp) enforces the budget for the incremental optimization attempt, from native event preparation through matching.

## Experiments and data

We evaluate two failure regimes. G1 allows at most one failed link at a time and G4 allows up to four.

| Experiment | FatTree | Probe density | Paired events | Paper |
|---|---|---|---:|---|
| [Network size](size/) | 30 and 42 pods | 50% | 2,560 | Figs. 21–22 and Tables II and III |
| [Probe density](density/) | 42 pods | 10%, 25%, 50%, 75%, 90% | 6,400 | Fig. 23 |

Across the four scenarios in the network size experiment at 50% probe density, `warm` reduced the mean per-event controller service time by **82.7%–87.4%** relative to `original`. Much of this gain came from avoiding repeated construction of the metric closure. In 42-pod G4, `hybrid` reduced the 95th percentile (P95) of event service time from 1,303.4 ms with `warm` to 629.3 ms.

The advantage of incremental replanning depends on probe density. As more ToR switches host probes, fewer odd-degree vertices remain outside the probe set, reducing the size of the matching problem for `original`. At 90% density in 42-pod G4, `original` averaged 374 ms per event and `warm` averaged 398 ms.

### Data for the figures and table

You can inspect the [four CSV files](experimental_datasets/) without building the solvers. The size and density experiments use different histories and time budgets even at the common 42-pod, 50% setting.

| File | Rows | Measurements |
|---|---:|---|
| [fig21.csv](experimental_datasets/fig21.csv) | 16 | Mean event service time and 95% confidence interval by method, network size, and failure regime at 50% probe density. |
| [fig22.csv](experimental_datasets/fig22.csv) | 1,280 | Event service times in milliseconds for all four methods on the same 42-pod events in the size experiment. |
| [fig23.csv](experimental_datasets/fig23.csv) | 40 | Mean event service time and pointwise 95% confidence interval by method, probe density, and failure regime on the 42-pod FatTree. |
| [table2.csv](experimental_datasets/table2.csv) | 4 | Mean history time in seconds for each method and the number of `hybrid` fallbacks across 640 events. |
| [table3.csv](experimental_datasets/table3.csv) | 4 | Mean service times (ms) for `cold` and `hybrid`, with event counts for each fallback group. |

In all four files, `k` is the number of pods, `density_pct` is the nominal percentage of ToR switches with probes, and `suite` identifies the failure regime (G1 or G4).

- **Figs. 21 and 23.** Plot `mean_ms` for each `policy_key` with `mean_low_ms` and `mean_high_ms` as the error bar endpoints. Each point summarizes 640 events. The intervals use 2,000 paired bootstrap resamples of eight complete histories.
- **Fig. 22.** For each method and regime, divide the number of service times strictly greater than a threshold `t` by 640 to obtain the plotted fraction. P95 is the 608th value in ascending order. Events are indexed by `history_id` (0–7) and `step` (1–80).
- **Table II.** A history includes initialization, 80 link events, and shutdown. The table reports means rounded to three decimal places in seconds. We compute the percentage changes in the paper from the unrounded history means.
- **Table III.** Group the paired events according to whether `hybrid` triggers fallback. For each group, compute the mean event service times of `cold` and `hybrid` on the same events.

## Build and run

The experiments run on the controller and require no physical switches or packet generator. We used an Intel Core Ultra 9 275HX under WSL2 Linux with Python 3.14.4, NumPy 2.5.4, and g++ 15.2.0. Allow several hours and several GB of free space for the full runs.

### Requirements

- Linux with glibc, `taskset` from util-linux, `curl`, and g++ with support for `-fmacro-prefix-map`.
- Python 3.11 or later with `venv` and `pip`. The size experiment also requires NumPy.
- [Blossom V v2.05](https://pub.ista.ac.at/~vnk/software.html) by Vladimir Kolmogorov. Review its research-use terms before downloading. When using the solver in research, cite *Blossom V: A New Implementation of a Minimum Cost Perfect Matching Algorithm*, Mathematical Programming Computation, 2009.

### Build the solvers

Run the commands from the repository root. Keep the Blossom V source archive outside the repository.

```sh
cd INT_Probe_Plus

python3 -m venv .venv
. .venv/bin/activate
python -m pip install numpy

curl -fL https://pub.ista.ac.at/~vnk/software/blossom5-v2.05.src.tar.gz \
    -o ../blossom5-v2.05.src.tar.gz
python build.py ../blossom5-v2.05.src.tar.gz
```

[build.py](build.py) works on a temporary copy of Blossom V. It suppresses the same seven progress messages as the original INT-probe implementation so the controller can read solver replies from standard output. It verifies all 17 source files against the [experiment checksums](common/blossom.sha256) before compiling. The script also accepts an unpacked source directory. Use `--only size` or `--only density` to build one experiment.

### Check the inputs and run a short test

```sh
python size/run.py --check-inputs
python density/run.py --check-inputs
python size/run.py --smoke --output results/size-test
python density/run.py --smoke --output results/density-test
```

Each short test runs all four methods on one G1 failure and its restoration, checks the paths, and writes summary files without bootstrap intervals.

### Run the full experiments

```sh
python size/run.py --cpu 0 --output results/size
python density/run.py --cpu 4 --output results/density
```

Run the two commands sequentially. The CPU numbers reproduce our assignments. Omit `--cpu` to use the first available logical CPU. Each run requires a new output directory. Service times and fallback counts depend on the machine and its load.

## Experimental setup

Each configuration uses eight histories of 80 events per failure regime. All links are operational at the start of each history. Each event changes one link. The four methods run sequentially on one logical CPU in the order recorded for each event.

- **G1.** Each failed link is restored before the next failure.
- **G4.** Failure and restoration are equally likely when one to three links are down. A failure occurs when all links are up, and a restoration occurs when four links are down.

### Probe placement and event histories

[Size inputs](size/inputs/) contain 32 compressed histories. The 30-pod and 42-pod networks have 225 and 441 probe sites, respectively. In the filenames, `p000` and `h000` identify the first probe placement and the first history. The loader reconstructs the topology and verifies the original input checksum.

[Density inputs](density/inputs/formal/) contain 80 histories. For example, `k42-d010-G1-h000.json` is the first G1 history at 10% density. The five densities use nested sets of 88, 221, 441, 662, and 794 probes on 882 ToR switches. Within each regime, corresponding histories share the same physical events across densities.

Before the full density experiment, all four methods process one additional failure per regime at 75% density using [separate warm-up inputs](density/inputs/warmup/). The runner saves these records under `warmup/` and starts each formal history with fresh solvers. Only the 6,400 formal events enter the summary.

The density runner verifies the SHA-256 checksum of each history header and the chain of event checksums before replay. Each event's `prefix_hash` refers to the preceding `input_hash`, starting with the header checksum.

### Time budgets

For each setting, we give equal weight to the four combinations of event type and failure regime in the pilot measurements. We halve the weighted median of the `cold` optimization times and round up to whole microseconds. Both regimes use the same recorded budget without recalibration.

| Experiment | 10% | 25% | 50% | 75% | 90% |
|---|---:|---:|---:|---:|---:|
| Size, 30 pods (ms) | — | — | 9.880 | — | — |
| Size, 42 pods (ms) | — | — | 163.276 | — | — |
| Density, 42 pods (ms) | 34.322 | 58.024 | 172.203 | 111.225 | 54.972 |

## Measurements and output files

Event service time covers request preparation, solving, path delivery, state commit, and any interrupted attempt and restart. Both experiments return the node sequence of each path. In the size experiment, the three INT-probe+ modes also return edge IDs and identify the extra traversals. Transmission of these outputs counts toward service time.

Outside the service interval, the runners check probe endpoints, coverage of surviving links, exclusion of failed links, and agreement on total path length across all four methods. They archive the records and compressed paths for each history.

| File | Contents |
|---|---|
| `events.csv` | One row per method and event, including service time, total path length in hops, and fallback status. Use the 42-pod rows from the size experiment for Fig. 22. |
| `histories.csv` | Initialization, event processing, shutdown, and total time for each method and history. |
| `summary.csv` | Mean service time and its 95% interval, P50, P95, mean history time, and fallback count. Use `mean_ms` for Figs. 21 and 23. Divide `history_ms` by 1,000 for the seconds in Table II. |
| `paired.json` (size) | Paired estimates and bootstrap intervals for service times, history cost ratios, and tail differences. |
| `paired_comparisons.csv` (density) | Paired percentage reductions in mean and P95 service time with confidence intervals. |

For the size experiment, compare `solve_ms` for `cold` and `warm` to measure the time saved in matching. For `warm`, `maintenance_ms` sums the `StartUpdate`, `UpdateCost`, and `FinishUpdate` stages. On fallback events, the stage timings describe the solve that returned the cover. The full cost of both attempts is included in `service_ms`.
