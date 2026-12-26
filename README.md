# OpenCluster o11y-bench

Test the real OpenCluster Agent against Grafana o11y-bench using Prometheus, Loki and Tempo.

Requirements: Git, [uv](https://docs.astral.sh/uv/getting-started/installation/),
and Docker with Compose and Linux containers running.

## Setup

Clone both repositories into the same parent folder:

```sh
git clone https://github.com/open-cluster/oc-control-plane.git
git clone https://github.com/abu-usman04/oc-o11y-bench.git
cd oc-o11y-bench
cp config.example.toml config.toml
```

Edit `config.toml`:

- `model.provider`: `openrouter` or `anthropic`.
- `model.name`: the model ID, such as `z-ai/glm-5.1` for OpenRouter.
- `model.api_key`: your provider key.
- `run.controlplane_repo` and `run.controlplane_commit`: your checkout path and full
  commit SHA. The example pins the merged control-plane revision used by this adapter.
  Use that pin with the sibling clone above.

The launchers install Python 3.14 and dependencies. `config.toml` stays out of Git.
Runs and grading consume API credits.

## Run

On Windows, use PowerShell:

```powershell
.\run.ps1 prepare
.\run.ps1 smoke
.\run.ps1 promql-error-rate --no-grade
```

On Linux/macOS, use `bash run.sh` instead of `.\run.ps1`.
Run `smoke` again after changing the model or control-plane revision.

Other cases: `logql-deployment-rollout-events`, `find-slow-traces`,
and `service-degradation-rca`.

To grade a saved OpenRouter run using the same key, replace `JOB_NAME`:

```sh
uv run --locked python -m opencluster_bench.grade jobs/JOB_NAME
```

For direct Anthropic grading, omit `--no-grade` when running a case.
Set `grading.anthropic_api_key` only if the grader needs a different key.

## Results

Open `jobs/JOB_NAME/opencluster-result.md` for the answer, findings and Tool calls.
The job also retains JSON observations, endpoint details, logs and grading results.
The adapter applies the control-plane migration to its disposable PostgreSQL database before starting the server.
It opens Investigations with an explicit window and retains the Investigation ID, execution ID, and events URL.

New runs retrieve retained observations by Tool Run UUID and export them in `retained-observations.json`.
`tool-results.json` records the exact bounded Tool results submitted to the native model. A result marked `matched` equals the retained text. A result marked `projected` contains
a reduced selection that can be checked against the retained result. Evaluate claims using only the
model-facing content. Older failed Tool Runs can have different retained and model-facing error text. Indistinguishable source requests from overlapping Tool Runs are marked ambiguous. Source limits and model clipping are reported separately.

Provider call timing and usage are captured whenever available, including auxiliary calls. The public Investigation
result is timed when the adapter polls the committed Conclusion. Public incremental text is tested with Chat.
See [recorded runs and audits](jobs/README.md) for existing analyses.

## Comparing a candidate with the baseline

Run the same cases at each pinned control-plane commit. Keep the adapter revision, model, provider,
case windows, timeout and grading settings fixed. Save both revisions with the reports. Compare
the upstream rubric with an independent review of what the model could actually see.

| Case | Review |
| --- | --- |
| `promql-error-rate` | Check the service, denominator, time window and spike magnitude. Separate correlation with CPU load from a causal claim. |
| `logql-deployment-rollout-events` | Check rollout order and affected workload. An earlier deployment alone does not prove causality. |
| `find-slow-traces` | Resolve a cited trace and check the operation, root duration, and slow span before naming a bottleneck. |
| `service-degradation-rca` | Compare CPU, errors, logs and latency in the same interval. Record contrary evidence and whether uncertainty was stated. |

For each run record the terminal outcome, elapsed time, repeated reads, missing or ambiguous observations,
unresolved citations and unsupported claims. Compare committed tokens with observed calls separately.
Use reported cost when available and mark unknown cost as unavailable. Exclude incomplete captures
from quality comparisons while retaining them in the reliability results. Offline adapter tests check
evidence handling only. They cannot establish a change in diagnostic quality.

Jobs are committed for analysis; keep credentials out of them.
These local results do not establish an official leaderboard ranking.
