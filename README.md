# ClusterTriage

ClusterTriage investigates failed or slow GPU training and inference jobs, finds the root cause with cited
evidence, and proposes a fix that a person approves.

![The web page: incidents arrive, a diagnosis cites its evidence, a person approves the fix](docs/img/demo.gif)

*The demo runs on recorded cases with the stand-in keyword model, not a language model.*

It is specific to GPU and ML jobs, measured on a labelled benchmark, and built to report accuracy, time, cost and
GPU energy per incident on self-served open models.

**Status:** the system works end to end and was tested with a real open model in three versions, on 19 and 20 December
2026. Its strongest result is caution: with the same model, tools and categories, version 3 passed on a wrong answer in
**1.1%** of runs, against **20.4%** for HolmesGPT (19.4 points fewer, 95% interval 8.6 to 31.2, permutation test
p = 0.004). Its lead in accuracy is suggestive, not established, and keyword rules written by the same author do as well
on our cases. **On logs from another project, 12.7% of its answers are wrong and passed on**, so a person must check
every diagnosis.

## Results

Qwen2.5-14B-Instruct on one NVIDIA L40S, 31 cases, each three times, four incidents at a time. The same categories,
model and tools for every system.

| | Version 3, team | Version 3, one agent | Version 3, no verifier | HolmesGPT 0.50.0 | Keyword rules² |
| --- | --- | --- | --- | --- | --- |
| Right cause, first answer | 89.2% | 76.3% | 94.6% | 74.2% | 93.5% |
| Right, and accepted without a person | 80.6% | 69.9% | 89.2% | 74.2% | 87.1% |
| Right cause in the top three | 97.8% | 91.4% | 97.8% | 84.9% | 93.5% |
| Wrong, and not escalated | 1.1% | 12.9% | 4.3% | 20.4%¹ | 0.0% |
| Evidence precision | 80.4% | 72.6% | 71.6% | not measured | not comparable |
| Time to diagnosis, median / p95 | 55.9 s / 145.3 s | 22.9 s / 111.4 s | 44.4 s / 58.8 s | 9.6 s / 117.1 s | under 1 s |
| Tokens per incident | 33,932 | 13,269 | 22,758 | 16,234 | none |
| Cost per incident, at $1.55 per GPU hour | $0.0082 | $0.0048 | $0.0057 | $0.0054 | none |
| GPU energy per incident | 5,474 J | 3,072 J | 3,833 J | 3,769 J | none |
| Run ID | `20261220-170051-vllm-b455c7` | `20261220-173033-vllm-single-agent-0ff84b` | `20261220-174800-vllm-no-verifier-810c4f` | `20261220-170220-holmesgpt-b455c7` | `20261219-225432-default-4b996c` |

- **The team passes on far fewer wrong answers than HolmesGPT**: 1.1% against 20.4% (p = 0.004). It is right 15.1
  points more often (95% interval 1.1 to 30.1), but only 10 of the 31 cases differ and the permutation test gives
  p = 0.09. It is about six times slower and costs half as much again.
- **The team beats one agent** by 12.9 points (1.1 to 25.8, p = 0.09) with the same prompts. Against the best single
  agent we measured, in version 2, the lead is 6.5 points, which is within chance.
- **Keyword rules score higher (93.5%, and 87.1% right without a person)**, though their author also wrote 26 of the 31
  cases. Running the rules first and the agents only when the rules find nothing is the obvious next design.
- **HolmesGPT saw less guidance than our agents.** Our harness gave it the list of categories but cut off the paragraph
  after it, which says when `unknown` is the right answer. This is fixed; HolmesGPT has not been run again since.
- Intervals and p values come from `bench/harness/stats.py`; see [Repeating the evaluation](docs/evaluation.md).
- Cost counts the GPU time each incident used. A GPU kept for ClusterTriage alone costs about $1,130 a month at $1.55 per hour.

¹ The HolmesGPT report pages show 25.8% here (54.5% on the hard cases), because they also count its wrong `unknown`
answers. The tables leave out `unknown` answers for every system, since an `unknown` is handed to a person.

² Regular expressions over the log text, no language model. Their author also wrote 26 of the 31 cases, so they show
how far simple rules go on these cases, not how they would do on a new cluster.

### Logs that we did not write

150 logs from the evaluation set of another project, GPUAlert, mostly synthetic or produced by injecting faults. No
version was tuned on these logs, but the changes in version 3 were made after reading failures of the same types in an
earlier sample. The logs come ten to a failure type.

| | Right | Wrong and passed on | Right when accepted |
| --- | --- | --- | --- |
| Version 1 | 75.3% | 8.7% | 68.3% |
| Version 2 | 74.7% | 22.0% | 51.5% |
| **Version 3** | **83.3%** | **12.7%** | **64.8%** |
| Version 3, one agent | 77.3% | 20.7% | 54.4% |
| Version 3, no verifier | 76.0% | 24.0% | 52.6% |
| Always answering `unknown` | 73.3% | 0% | no answer accepted |
| Keyword rules | 100.0% | 0% | 100.0% |

- **Version 3 repairs most of the damage of version 2.** Wrong answers that are passed on fell by 9.3 points (interval
  3.3 to 16.0). Counted by failure type rather than by log, the interval is 2.0 to 18.7 and p = 0.06.
- **Answering `unknown` to everything scores 73.3%**, because most of these logs have no cause in our list. Compare
  the systems on the last two columns.
- **It is still not careful enough.** About one accepted answer in three is wrong, and version 1 passed on fewer.
- For 110 of the 150 logs the right answer is `unknown`, because the failure is not in our list.

Run IDs, in the order of the table: `20261220-165901-gpualert3-vllm-e2f36c`, `20261220-172331-gpualert3-vllm-v2-99481f`,
`20261220-170012-gpualert3-vllm-b455c7`, `20261220-170146-gpualert3-vllm-single-agent-0ff84b`,
`20261220-171445-gpualert3-vllm-no-verifier-810c4f`, and for the rules `20261220-165653-gpualert3-default-6ba983`.

### Harder cases

Eleven cases where no log line names the cause, the words point to a wrong cause, or the cause is not in our list.
They were written after version 3 was frozen, so no version was tuned on them. The same author wrote the keyword rules.

| 11 hard cases, three runs each | Version 3, team | Version 3, one agent | Version 3, no verifier | Version 2, team | HolmesGPT | Keyword rules |
| --- | --- | --- | --- | --- | --- | --- |
| Right cause, first answer | 69.7% | 54.5% | 81.8% | 72.7% | 45.5% | 63.6% |
| Right cause in the top three | 90.9% | 75.8% | 87.9% | 72.7% | 63.6% | 63.6% |
| Wrong, and not escalated | **3.0%** | 12.1% | 15.2% | 15.2% | 36.4% | 0.0% |
| Cause in our list: right (of 21) | 12 | 10 | 18 | 15 | 9 | 9 |
| Cause not in our list: `unknown` (of 12) | 11 | 8 | 9 | 9 | 6 | 12 |
| Time to diagnosis, median | 74.5 s | 40.7 s | 46.8 s | 67.0 s | 10.1 s | not measured |
| Cost per incident, at $1.55 per GPU hour | $0.0115 | $0.0074 | $0.0056 | $0.0102 | $0.0084 | not measured |

- **Version 3 is the most careful:** 1 wrong answer passed on in 33 runs. It pays with `unknown` for many real causes.
- **Without the verifier it finds more causes** (81.8%) and passes on five times as many wrong answers: the same trade as
  on outside logs.
- With 11 cases, none of the differences in right answers is larger than chance. Version 3 passes on fewer wrong answers
  than HolmesGPT by 33.3 points (interval 9.1 to 60.6), but with 4 cases that differ the permutation test gives p = 0.13.

Run IDs, in this order: `20261220-231117-hard-vllm-b455c7`, `20261220-232607-hard-vllm-single-agent-0ff84b`,
`20261220-233544-hard-vllm-no-verifier-810c4f`, `20261220-234307-hard-vllm-v2-99481f`, `20261220-231143-holmesgpt-hard-b455c7`,
`20261220-235743-hard-default-6ba983`.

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
[the project documentation](docs/PROJECT.md#16-benchmark-and-results), all reports in [reports/](reports/). Runs that do
not count are kept with the reason in [reports/discarded/](reports/discarded/).

## How it works

![Architecture: sources, API, orchestrator with supervisor, four specialists, diagnosis and verifier, then a proposed fix that a person approves](docs/img/architecture.svg)

- Agents have read-only tools. They cite evidence by label and cannot write it themselves.
- The verifier reads the cited evidence again before a diagnosis is accepted.
- Actions come from a list of four, apply only to the job in question, and need approval.

## Quick start

Needs Docker, Python 3.12 and [uv](https://docs.astral.sh/uv/). No GPU.

```bash
make install
make demo        # Windows: .\make.ps1 demo
```

This starts the whole system with recorded failures and the mock model, submits three incidents and opens the web
page. Sign in with `CLUSTERTRIAGE_API_KEY` from the generated `.env` file. `make eval` runs the benchmark.

## Documentation

| Document | For |
| --- | --- |
| [Project documentation](docs/PROJECT.md) | Running, operating and extending the system |
| [Design decisions](docs/DECISIONS.md) | Why it is the way it is |
| [Repeating the evaluation](docs/evaluation.md) | Running the benchmark, on a laptop or a GPU cluster, and comparing runs |
| [GPU energy](docs/energy.md) | How joules per incident are measured |

## Why several agents?

Specialists keep prompts short and work in parallel, and a separate verifier can disagree with the author. Whether
this beats one agent with all tools is an experiment, not a belief. In version 1 it did not. In version 3 the team is
right more often on our cases, at 1.7 times the cost, and on outside logs its lead in accuracy is within chance. The
clearest gain is the verifier: without it, wrong answers that are passed on rise from 12.7% to 24.0% on outside logs.

## Comparison and related work

The evaluation runs [HolmesGPT](https://github.com/HolmesGPT/holmesgpt) 0.50.0 on the same cases, with the same
model, the same 18 read-only tools, the same categories and the same metering. It was right in 74.2% to 75.3% of the
runs, whichever version of the categories it was given. It scored higher than our version 1 and lower than versions 2 and 3. It has no
step that holds back a doubtful answer, so about one answer in five was wrong and looked like any other. It is
also much faster. It was not run on the outside logs.

| System | Difference |
| --- | --- |
| HolmesGPT, K8sGPT | General Kubernetes troubleshooting. ClusterTriage covers GPU and ML failures |
| TSGuard, GPUAlert, AMD MaxText-Slurm | Closest in topic. ClusterTriage adds an open benchmark, a verifier and approved actions |

More in [docs/related-work.md](docs/related-work.md).
