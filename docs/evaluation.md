# Repeating the evaluation

The published results were measured with Qwen2.5-14B-Instruct on one NVIDIA L40S, on a Slurm cluster, on 19 and 20
December 2026, with the version 3 prompts. Every report, with its run ID, configuration hash and prompt hashes, is in
[reports/](../reports/).

## Without a GPU

```bash
make eval                      # all cases, the keyword mock model, three repeats
uv run clustertriage eval --cases smoke --repeats 1 --baseline bench/baseline.json   # the regression gate CI runs
```

The mock validates the pipeline and says nothing about a real model.

## On a Slurm cluster with a GPU

Everything goes into one work folder, `$CLUSTERTRIAGE_WORK`, by default `$SCRATCH/clustertriage`.

```bash
mkdir -p $SCRATCH/clustertriage && cd $SCRATCH/clustertriage && git clone <repository> repo && cd repo
sacctmgr -nP show assoc user=$USER format=account,partition     # find your account
sinfo -o "%P %G %D"                                             # find a GPU partition
bash deploy/slurm/prepare.sh                                    # models and packages, on a login or transfer node
image=$(sbatch --parsable --account=<account> --partition=<CPU partition> deploy/slurm/image.sbatch)
sbatch --dependency=afterok:$image --kill-on-invalid-dep=yes \
  --account=<account> --partition=<GPU partition> deploy/slurm/eval.sbatch
```

- The default model needs a GPU with about 40 GB or more. On a 24 GB card run
  `MODEL=Qwen/Qwen2.5-7B-Instruct REVISION=a09a35458c702b33eeacc393d103063234e8bc28` before both commands, and put
  the same model in `configs/eval/vllm.yaml`.
- The job asks for 4 hours. `STAGES="main" sbatch ...` runs only the main evaluation.
- Build the container image in a job, not on a login node: login nodes often limit memory, and `/tmp` may count
  against it.
- With the image layers already cached, `VLLM_IMAGE=oci:$CLUSTERTRIAGE_WORK/apptainer-cache/cache/blob` avoids a download.
- `sbatch --test-only` with the same options prints an estimated start time and submits nothing.
- Copy `reports/*` back, then build the tables with `clustertriage compare`.

`make rehearse` runs `eval.sbatch` on any Linux machine with stand-ins for the container, the GPU tools and
HolmesGPT. On a Linux machine with a GPU and no Slurm, use `deploy/docker/vllm.compose.yaml`.

## Comparing two runs

```bash
uv run python -m bench.harness.stats reports/<A>.json reports/<B>.json --metric passed_wrong
```

It prints the difference, a 95% bootstrap interval and a paired permutation test. Each case is one unit, with all
its repeats. For the outside logs add `--group gpualert`: they come ten to a failure type, and grouping keeps one easy
failure type from counting as ten independent wins. Metrics: `right`, `passed_wrong` (wrong, not escalated and not
`unknown`) and `accepted_and_right` (what a user receives without a person stepping in).

## Prices

Cost uses `gpu_hourly_usd: 1.55` in `configs/eval/vllm.yaml`, the median on-demand price of an NVIDIA L40S in
December 2026. It counts the GPU time each incident used. A GPU kept for ClusterTriage alone costs about $1,130 a month at
that price, whatever the number of incidents.

## Not yet measured

- HolmesGPT on the outside logs, and HolmesGPT with the full category guidance (see the note in the README).
- A hosted model against the self-served one.
- Summary quality, judged by people or by a model.
