# ClusterTriage

**Root-cause analysis for failed and slow GPU jobs, with cited evidence and a verifier that says "I don't know"
instead of guessing.**

When a training or inference job fails on a GPU cluster, someone has to read the logs, metrics, job script and library
versions to find out why. ClusterTriage does that reading. It takes an incident from Slurm, Kubernetes, Alertmanager
or its API and investigates it with a team of specialist agents. It then names one of 15 root-cause categories and cites
the log lines and metrics behind it. A separate verifier checks that evidence before anyone sees the answer. The fix it
proposes runs only after a person approves it.

It runs on a self-served open model. Every incident is metered for time, tokens, cost and GPU energy.

## Results at a glance

Measured with Qwen2.5-14B-Instruct on one NVIDIA L40S. Every system gets the same model, the same 18 read-only tools,
the same categories and the same guidance. Each case runs three times. Intervals are 95% bootstrap intervals over
cases, and p values come from a paired permutation test.

| | Result | Evidence |
| --- | --- | --- |
| **Wrong answers passed on, against HolmesGPT** | **0 of 93 runs, against 17.2% for HolmesGPT** | 17.2 points fewer (interval 6.5 to 29.0), p = 0.007. Both run at the same time on identical nodes |
| **When it answers, it is right** | **75 of 76 and 66 of 66 accepted answers correct** | Two separate runs of the 31 benchmark cases. Everything else went to a person |
| **The verifier halves wrong answers on unseen logs** | **12.7% passed on with it, 24.0% without** | 150 logs from another project. 11.3 points fewer (4.7 to 18.7), p = 0.016 counting by failure type |
| **Right cause in its top three** | **97.8% and 98.9%** | Two runs of the 31 cases. HolmesGPT: 82.8% |
| **Never acted on its own** | **0 unsafe actions in 41 runs** | The action policy blocked 346 unsafe proposals. Every action needs a person's approval |
| **Cheap to run** | **about 1 cent and 6 kJ of GPU energy per incident** | $0.0082 to $0.0089 per incident on the 31 cases, at $1.55 per L40S hour |

Every number above comes from a report in [reports/](reports/). The run IDs are listed under
[Detailed results](#detailed-results).

### What these results do not show

Reading the limits next to the results is part of the claim:

- **It is not proven more accurate than HolmesGPT.** It is right in 86.0% of runs against 77.4% (p = 0.37). Its
  advantage is caution: it escalates what it cannot support. HolmesGPT is also faster, with a median of 23 s against 58 s.
- **The benchmark has one author.** Keyword rules by the same author score 93.5% on its 31 cases. That is why we also
  measure on [150 logs we did not write](#logs-that-we-did-not-write) and on [11 hard cases](#harder-cases) written
  after the prompts were frozen. On the hard cases, the rules drop to 63.6%.
- **A person still has to check.** On the outside logs, about one accepted answer in three is wrong. ClusterTriage is
  built for human approval, not for running fixes unattended.
- **It has not met a live cluster yet.** The Slurm, Prometheus and Kubernetes backends are tested against recorded
  replies, and approved actions go to a recorder that changes nothing.

## Why the numbers can be trusted

- **Same conditions for every system.** HolmesGPT 0.50.0 gets our model, our 18 read-only tools and our categories,
  with its own tools switched off. In the final comparison, both systems started at the same moment on identical
  L40S nodes.
- **Statistics that respect the data.** Repeats of one case are not independent, so each case is one unit. Outside logs
  are grouped by failure type. One command reproduces every interval:
  `uv run python -m bench.harness.stats A.json B.json --metric passed_wrong`.
- **Nothing hidden.** Every report is in the repository, with its git SHA, config hash and the hash of every prompt.
  Runs that do not count are kept, each with its reason, in [reports/discarded/](reports/discarded/).
- **Held-out data.** The hard cases were written after version 3 was frozen. The outside logs come from another project.
  15 of the 31 cases were held back during development.

## How it works

![Architecture: sources, API, orchestrator with supervisor, four specialists, diagnosis and verifier, then a proposed fix that a person approves](docs/img/architecture.svg)

1. An incident arrives from Slurm, Kubernetes, Alertmanager, the API or the command line.
2. A supervisor plans the investigation. Log, metrics, configuration and knowledge specialists collect evidence with
   read-only tools.
3. The diagnosis names a category, a summary, a confidence and the alternatives considered. It cites evidence by label;
   the model cannot write evidence itself.
4. The verifier reads the cited evidence again and tries to find fault. If it is not convinced, the answer is `unknown`
   and the incident goes to a person.
5. A fix is proposed from a list of four actions, limited to the job in question. Nothing runs until a person approves.

It comes as one Docker Compose stack for a laptop, a Helm chart for Kubernetes, and Slurm scripts for running the model
with vLLM on a GPU node.

## Quick start

Needs Docker, Python 3.12 and [uv](https://docs.astral.sh/uv/). No GPU.

```bash
make install
make demo        # Windows: .\make.ps1 demo
```

This starts the whole system with recorded failures and a stand-in model, submits three incidents and opens the web
page. Sign in with `CLUSTERTRIAGE_API_KEY` from the generated `.env` file. `make eval` runs the benchmark, and
[Repeating the evaluation](docs/evaluation.md) explains how to run it against a real model on a GPU cluster.

## Detailed results

### The 31 benchmark cases

| | Version 3, team | Version 3, team, run again¹ | Version 3, one agent | Version 3, no verifier | HolmesGPT 0.50.0¹ | Keyword rules² |
| --- | --- | --- | --- | --- | --- | --- |
| Right cause, first answer | 89.2% | 86.0% | 76.3% | 94.6% | 77.4% | 93.5% |
| Right, and accepted without a person | 80.6% | 71.0% | 69.9% | 89.2% | 77.4% | 87.1% |
| Right cause in the top three | 97.8% | 98.9% | 91.4% | 97.8% | 82.8% | 93.5% |
| **Wrong, and not escalated** | **1.1%** | **0.0%** | 12.9% | 4.3% | 17.2% | 0.0% |
| Evidence precision | 80.4% | 76.5% | 72.6% | 71.6% | not measured | not comparable |
| Time to diagnosis, median / p95 | 55.9 s / 145.3 s | 58.4 s / 161.1 s | 22.9 s / 111.4 s | 44.4 s / 58.8 s | 22.8 s / 163.0 s | under 1 s |
| Tokens per incident | 33,932 | 37,702 | 13,269 | 22,758 | 17,923 | none |
| Cost per incident, at $1.55 per GPU hour | $0.0082 | $0.0089 | $0.0048 | $0.0057 | $0.0082 | none |
| GPU energy per incident | 5,474 J | 5,958 J | 3,072 J | 3,833 J | 5,286 J | none |
| Run ID | `20261220-170051-vllm-b455c7` | `20261222-152721-vllm-7874dd` | `20261220-173033-vllm-single-agent-0ff84b` | `20261220-174800-vllm-no-verifier-810c4f` | `20261222-152722-holmesgpt-7874dd` | `20261219-225432-default-4b996c` |

- **Against HolmesGPT, run side by side:** 0.0% wrong answers passed on against 17.2% (interval 6.5 to 29.0 points,
  p = 0.007). Against the first team run the gap is 16.1 points (5.4 to 29.0, p = 0.02). Right answers: 86.0%
  against 77.4%, within chance (p = 0.37). The team escalates more, so HolmesGPT gives more right answers without a
  person (77.4% against 71.0%, also within chance).
- **Against one agent with the same prompts:** the team passes on 11.8 points fewer wrong answers (2.2 to 23.7,
  p = 0.06) and is right 12.9 points more often (1.1 to 25.8, p = 0.09). Both lean the team's way, but neither is
  established. The team costs 1.7 times as much.
- **Without the verifier** it is right more often (94.6%) but passes on four times as many wrong answers.
- **Repeatability:** running the team again changed it by less than chance (3.2 points fewer right, p = 0.56).
- **Keyword rules** score 93.5%, but their author also wrote 26 of the 31 cases. Running the rules first and the agents
  only when the rules find nothing is the obvious next design.

¹ Run at the same time on 22 December 2026, with the same prompts as the first team run. Earlier HolmesGPT runs were not
given the paragraph that says when `unknown` is right; with it, HolmesGPT improved by less than chance (74.2% to 77.4%
right, 20.4% to 17.2% passed on). An `unknown` is handed to a person, so it counts as escalated for every system.

² Regular expressions over the log text, no language model. They show how far simple rules go on cases written by the
same person, not how they would do on a new cluster.

### Logs that we did not write

150 logs from the evaluation set of another project, GPUAlert, mostly synthetic or produced by injecting faults. No
version was tuned on them, though version 3 was changed after reading failures of the same types in an earlier sample.
For 110 of the 150 the right answer is `unknown`, because the failure is not in our list.

| | Right | Wrong and passed on | Right when accepted |
| --- | --- | --- | --- |
| Version 1 | 75.3% | 8.7% | 68.3% |
| Version 2 | 74.7% | 22.0% | 51.5% |
| **Version 3** | **83.3%** | **12.7%** | **64.8%** |
| Version 3, one agent | 77.3% | 20.7% | 54.4% |
| Version 3, no verifier | 76.0% | 24.0% | 52.6% |
| Always answering `unknown` | 73.3% | 0% | no answer accepted |
| Keyword rules | 100.0% | 0% | 100.0% |

- **The verifier is the clearest gain:** without it, wrong answers passed on rise from 12.7% to 24.0% (11.3 points,
  4.7 to 18.7, p = 0.016 counting by failure type).
- **Version 3 is right more often than answering `unknown` to everything** (+10.0 points, 0.7 to 19.3), which is the
  baseline to beat here, and it passes on 9.3 points fewer wrong answers than version 2 (3.3 to 16.0).
- **It is still not careful enough on unfamiliar logs:** about one accepted answer in three is wrong, and version 1
  passed on fewer.
- The keyword rules score 100% because they were written after reading these failure types, so they are no test of
  generality here.

Run IDs, in the order of the table: `20261220-165901-gpualert3-vllm-e2f36c`, `20261220-172331-gpualert3-vllm-v2-99481f`,
`20261220-170012-gpualert3-vllm-b455c7`, `20261220-170146-gpualert3-vllm-single-agent-0ff84b`,
`20261220-171445-gpualert3-vllm-no-verifier-810c4f`, and for the rules `20261220-165653-gpualert3-default-6ba983`.

### Harder cases

Eleven cases where no log line names the cause, the words point to a wrong cause, or the cause is not in our list. They
were written after version 3 was frozen.

| 11 hard cases, three runs each | Version 3, team | Version 3, team, run again¹ | Version 3, one agent | Version 3, no verifier | Version 2, team | HolmesGPT¹ | Keyword rules |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Right cause, first answer | 69.7% | 60.6% | 54.5% | 81.8% | 72.7% | 48.5% | 63.6% |
| Right cause in the top three | 90.9% | 78.8% | 75.8% | 87.9% | 72.7% | 57.6% | 63.6% |
| Wrong, and not escalated | **3.0%** | 12.1% | 12.1% | 15.2% | 15.2% | 24.2% | 0.0% |
| Cause in our list: right (of 21) | 12 | 10 | 10 | 18 | 15 | 7 | 9 |
| Cause not in our list: `unknown` (of 12) | 11 | 10 | 8 | 9 | 9 | 9 | 12 |
| Time to diagnosis, median | 74.5 s | 58.6 s | 40.7 s | 46.8 s | 67.0 s | 39.3 s | not measured |
| Cost per incident, at $1.55 per GPU hour | $0.0115 | $0.0097 | $0.0074 | $0.0056 | $0.0102 | $0.0112 | not measured |

- **Version 3 passed on the fewest wrong answers of any model-based system:** 1 in 33 runs. Run again, it passed on 4,
  as many as one agent and half as many as HolmesGPT (8). It pays with `unknown` for some real causes.
- **Without the verifier it finds more causes** (81.8%) and passes on five times as many wrong answers: the same trade
  as on the outside logs.
- With 11 cases, no difference here is larger than chance. Against HolmesGPT, run side by side: 12.1 points fewer
  wrong answers passed on (-9.1 to 36.4, p = 0.50), 12.1 points more right (p = 0.58).

Run IDs, in this order: `20261220-231117-hard-vllm-b455c7`, `20261222-153222-hard-vllm-7874dd`,
`20261220-232607-hard-vllm-single-agent-0ff84b`, `20261220-233544-hard-vllm-no-verifier-810c4f`,
`20261220-234307-hard-vllm-v2-99481f`, `20261222-153256-holmesgpt-hard-7874dd`, `20261220-235743-hard-default-6ba983`.

### Three versions

| | Version 1 | Version 2 | Version 3 |
| --- | --- | --- | --- |
| What changed | First build | Answer forms are explained to the model | Each category says what does not belong to it |
| Right, our 31 cases | 62.4% | 87.1% | 89.2% |
| Wrong and passed on, our 31 cases | 2.2% | 4.3% | 1.1% |
| Right, the 15 held-back cases | 68.9% | 95.6% | 86.7% |
| Wrong and passed on, held-back cases | 0.0% | 0.0% | 0.0% |
| Right, outside logs | 75.3% | 74.7% | 83.3% |
| Wrong and passed on, outside logs | 8.7% | 22.0% | 12.7% |
| Run ID, our cases | `20261220-023508-vllm-e2f36c` | `20261220-035432-vllm-638598` | `20261220-170051-vllm-b455c7` |

Version 3 says `unknown` more often, which costs some held-back cases. All tables, intervals and earlier runs are in
[the project documentation](docs/PROJECT.md#16-benchmark-and-results).

## Documentation

| Document | For |
| --- | --- |
| [Project documentation](docs/PROJECT.md) | Running, operating and extending the system |
| [Design decisions](docs/DECISIONS.md) | Why it is the way it is |
| [Repeating the evaluation](docs/evaluation.md) | Running the benchmark, on a laptop or a GPU cluster, and comparing runs |
| [GPU energy](docs/energy.md) | How joules per incident are measured |
| [Security](SECURITY.md) | Reporting a security problem, and supported versions |
| [Changelog](CHANGELOG.md) | What changed in each version |

## Related work

| System | Difference |
| --- | --- |
| [HolmesGPT](https://github.com/HolmesGPT/holmesgpt), K8sGPT | General Kubernetes and cloud troubleshooting. ClusterTriage covers GPU and ML failures, and holds back answers it cannot support |
| TSGuard, GPUAlert, AMD MaxText-Slurm | Closest in topic. ClusterTriage adds an open benchmark, a verifier and approved actions |

More in [docs/related-work.md](docs/related-work.md).
