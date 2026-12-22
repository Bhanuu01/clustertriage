# Changelog

## 0.4.0 (22 December 2026)

**JobDx is now ClusterTriage.** Only the name changed; behaviour is the same as 0.3.1.

**Upgrading.**
- The Python package and the command are now `clustertriage`.
- Every `JOBDX_*` setting is now `CLUSTERTRIAGE_*`. Rename them in your `.env`, Helm values and `notify.env`.
- The Helm chart is now `deploy/helm/clustertriage`.
- The Docker image is now `clustertriage`, and the compose project and its Postgres user and database are too.
- `notify.sh` reads `/etc/clustertriage/notify.env`.
- CI builds and scans the Docker image but no longer publishes it to the GitHub container registry.
- The logger, tracer and trace attributes use the new name. Prometheus metric names have no product prefix and are unchanged.

**Results.** HolmesGPT was run again with the full category guidance, at the same time as the team on identical L40S
nodes (runs `…-7874dd`). The team still passes on far fewer wrong answers on the 31 cases: 0.0% against 17.2% (p = 0.007). Its
lead in right answers (86.0% against 77.4%) and everything on the 11 hard cases are within chance. The README and
`docs/PROJECT.md` show the new runs, and the caveat that HolmesGPT had not been run again is gone.

**Not renamed.** Prompt versions v1 to v3 and the files in `reports/` keep their old names, because they are the
recorded inputs and outputs of the published results.

## 0.3.1 (22 December 2026)

Hardening before the first outside installation. Every fix has a regression test.

**Upgrading.** Run `clustertriage migrate` (the Helm chart now does it before the new pods start). Idempotency keys are now
kept per caller. `prompts_version` defaults to `v4`, which is `v3`
with the product's name corrected; the published evaluation configs stay on `v3`. The Slurm scripts read
`CLUSTERTRIAGE_WORK`; `CM_WORK` and an existing `$SCRATCH/clustermedic` folder are still used. `notify.sh` reads its URL
and key from `/etc/clustertriage/notify.env` (read as `KEY=value` lines, never run), because slurmctld passes no other
environment to the epilog.

**No duplicates from the upgrade.** Fingerprints now include the `cluster` label when an alert has one, a Slurm
job's end time, and titles with line breaks turned into spaces; Idempotency-Keys are kept per caller. A report of
something stored by an earlier version (an alert still firing during the upgrade, a Slurm job reported again, a
retry with an old key) is still matched to its incident by comparing the stored fields, so a requeued job, with a
new end time, is a new incident. Migration `0003` adds the index this lookup uses.

- **Logs.** Large files are read as their first and last lines, with the right line numbers (estimated beyond the
  first GiB of a job, and then marked `#L~`), so the error at the end of a long log is no longer lost. A job reads
  at most 64 files and 64 MiB, and is read again only when one of its files changes. A log that is still growing is
  counted on from where the last read stopped, so its line numbers stay the same and the verifier finds its evidence. A job's files must contain its ID as a whole number (job 4813 no longer reads
  `slurm-48137.out`). Symbolic links, files outside the log folder, compressed files and version files are skipped;
  an unreadable file is reported as an outage, not as an empty log. NUL bytes are removed. File names that could
  pass for evidence lines or tags, and anything that is not a regular file, are skipped.
- **Tool arguments.** Job IDs, node names, Kubernetes names and repository paths are checked strictly. The node,
  namespace, pod and repository are fixed to the incident, so text in a log cannot point an agent elsewhere. A job
  on several nodes (`gpu[01-04]`) may read any of them; an incident with no node may name a short cluster host name
  that starts with a letter (so not an address such as `2130706433`, and not `localhost`).
  Alerts take their node from the `instance` label when they have no `node` label. Job IDs
  are escaped in PromQL. The tags around untrusted text are escaped in any spelling: text is normalised (NFKC),
  invisible characters are removed and every kind of line break is flattened, also in evidence references.
- **Ingest.** Ingest keys get a receipt, not the diagnosis, also for a duplicate. Idempotency keys are per caller; the
  same key with a different body is a 409. Incidents have a `cluster` field, and a requeued Slurm job with a new end
  time is a new incident. One malformed Alertmanager alert is skipped instead of failing its group; overlong labels
  are cut. Control characters are removed from incident fields.
- **Actions.** Undoing an action needs as many people as approving it, and the executor checks the requests in the
  database. The executor checks the action policy again before running, and an action refused that way ends as
  failed. Approved actions whose message was lost are
  run by a sweep, and incidents left open by a race between a person and the executor are settled. A failed action
  escalates the incident, also after another action is rejected. Decisions are refused unless the incident is
  awaiting approval. Actions the default recorder only wrote down show "Recorded, not run". A failed undo is
  logged as an error, counted in `action_rollbacks_failed_total` and recorded in the audit log, also when the
  executor stopped in the middle of it.
- **Queue and worker.** A worker no longer dies when an ack fails or a message is malformed. When Redis loses the
  consumer group, it is created again. Dead letters are capped at 10,000, and a failing dead-letter handler no
  longer loses the message.
- **Model gateway.** A malformed reply is retried, without counting against the server, so replies that break for
  one request cannot open the breaker for all; ten in a row (a broken proxy) still count. An error body in a 200
  reply fails the request at once, unless it says the upstream is busy or failing (a 429 or 5xx code, or words such
  as "rate limit" or "overloaded"). An incident's own deadline no longer counts against
  the model server, so it cannot open the circuit breaker for everyone. Requests arriving while the breaker tests
  the server wait for the result instead of failing. A failure to record a reply no longer loses it.
- **Database.** The first migration is written out table by table instead of calling `create_all`, so later
  migrations work on new installations; a test checks that the migrations build exactly the models' schema.
  Incidents are indexed by creation time.
- **Helm.** `extraEnv` and `envFrom` for the API, worker and executor, `imagePullSecrets`, and `api.secureCookies`.
  Migrations run as a pre-install and pre-upgrade hook. Disruption budgets only when there is more than one replica.
  Installed, used and upgraded on a kind cluster (Kubernetes 1.37); every rendered resource passes kubeconform.
- **Slurm hook.** `notify.sh` sends the cluster name and end time, names array tasks `<job>_<task>`, never fails the
  epilog, and warns against putting the ingest key in users' batch scripts.
- **Benchmark.** `bench/harness/stats.py` computes the intervals and permutation tests quoted in the README. The
  HolmesGPT harness now passes the full category guidance; the published HolmesGPT runs did not have it. The README
  leads with wrong answers passed on, shows the keyword rules next to every number, and states the limits of the
  outside logs and the cost figures.
- `SECURITY.md`, and `docs/evaluation.md` for repeating the evaluation. Personal and planning documents are no longer
  part of the repository.

### Also in this release

- **Renamed** from ClusterMedic to ClusterTriage: the old name was taken on GitHub. The command is `clustertriage`, environment
  variables start with `CLUSTERTRIAGE_`. Reports, benchmark data and the prompts of versions 1 to 3 keep the old name.
- Eleven harder cases in `bench/cases_hard/`, kept apart from the first 31: no log line names the cause, the words point
  to a wrong cause, or the cause is not in our list. `clustertriage eval --hard`, and `HARD=1` for the Slurm job.
- **Fixed:** on a shared GPU node, a job could send its requests to another user's server on the same port. Each job now
  picks free ports, and refuses a port that already answers.
- A demo GIF and an architecture image in `docs/img/`.
- Costs at $1.55 per GPU hour, the median on-demand price of an L40S in December 2026, instead of $1. Reports were
  written at $1, and the documents show their costs times 1.55. The price is no longer part of the config hash, so all
  hashes changed once.
- **Fixed:** HolmesGPT's answer `unknown` counted as a wrong answer passed on, because it has no escalation step. It now
  counts as escalated, as ours does. Its figures on the 31 cases fall by 1 to 5 points.

Result on the hard cases: version 3 is right in 69.7% and passes on 3.0% wrong answers. Keyword rules 63.6% and 0%,
HolmesGPT 45.5% and 36.4%.

## 0.3.0 (20 December 2026)

After the overconfidence of version 2 on outside logs.

- Prompts version 3: each category says what does not belong to it, and `unknown` is a right answer, not a defeat.
- Switches for experiments: `pipeline.second_look`, `pipeline.blind_check` and `prompt_overrides`.
- Outside logs: the line that names the injected failure is removed, and there is a third sample.
- **Fixed:** a diagnosis could be accepted when the verifier had dropped its last line of evidence and only runbooks, or
  nothing, remained. It is now refused. Found in the results of version 3, which were measured before this fix.
- Drafts of a blog post and a LinkedIn post.

Result: 89.2% right and 1.1% wrong and passed on, on our cases. On unseen outside logs 83.3% and 12.7%, against 74.7% and
22.0% for version 2 and 75.3% and 8.7% for version 1. Known loss: 86.7% on held-back cases, against 95.6%.

## 0.2.0 (20 December 2026)

After the first evaluation with a real model.

- Answer forms are explained in the prompt, and every field is required. Prompts version 2.
- A specialist that reports nothing is asked once more.
- The verifier checks each cited line, names lines that speak against a diagnosis, and gives a reason. A doubted
  diagnosis is accepted only if a second round confirms it.
- Energy is read only from the GPUs of the job. With two model servers, each names its own GPU.
- HolmesGPT baseline: real model limits, the same incident text as our agents, time counted from its first model
  request, repeated requests after lost connections, and refused requests are never scored.
- Evaluation: transcripts, a second sample of outside logs, a study and held-back split, and a rehearsal of the Slurm
  job without a cluster (`make rehearse`).
- Slurm: the container image is built in a CPU job. All downloads stay in one folder.
- CI: the Trivy action is pinned to a patched release.

Result: 87.1% right, against 62.4% before, and 95.6% against 68.9% on held-back cases. Known regression: on outside
logs, wrong answers that are passed on rose from 3.3% to 24.0%.

## 0.1.0 (19 December 2026)

First version.

- Orchestrator state machine with checkpoints, budgets and resume.
- Supervisor, log, metrics, config and knowledge agents, verifier, remediation planner.
- Eight read-only MCP servers with real and recorded backends, and a gated actions server.
- Model gateway with routing, retries, circuit breakers, fallback, metering, recording and replay.
- Approval flow with roles, two-person rule, audit log and rollback. REST API and web UI.
- Incidents from Slurm, Kubernetes pods, Alertmanager, API and command line.
- Benchmark of 31 cases, 5 of them captured from real failures. Evaluation, ablations, external corpus,
  HolmesGPT baseline.
- GPU energy and time attribution per request.
- Docker Compose stack, Helm chart, Slurm jobs, Grafana dashboard, CI workflow.
