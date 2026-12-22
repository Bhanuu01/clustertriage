#!/usr/bin/env bash
# Slurm job-failure hook. Run it from EpilogSlurmctld on the controller:
#   EpilogSlurmctld=/path/notify.sh
# slurmctld runs it with only SLURM_* variables, so the settings come from a file that only root
# and the SlurmUser can read (chmod 600):
#   /etc/clustertriage/notify.env    CLUSTERTRIAGE_URL=https://clustertriage.example.org
#                            CLUSTERTRIAGE_API_KEY=<a key with the ingest role>
# CLUSTERTRIAGE_NOTIFY_ENV names another file. Do not call this from users' batch scripts: the key would then
# be in every job's environment, and anyone could report other people's jobs.
# It always exits 0, so an unreachable ClusterTriage never makes Slurm treat the epilog as failed. Problems
# go to syslog with the tag clustertriage-notify.
set -uo pipefail
settings=${CLUSTERTRIAGE_NOTIFY_ENV:-/etc/clustertriage/notify.env}
complain() { logger -t clustertriage-notify -- "$*" 2>/dev/null || echo "clustertriage-notify: $*" >&2; }
# The file is read, not run: only these two settings are taken, and a "$" or a space in a value is
# kept as it is. Surrounding quotes are removed.
if [ -r "$settings" ]; then
  if [ -n "$(find "$settings" -perm -004 2>/dev/null)" ]; then
    complain "$settings can be read by every user; it holds an API key (chmod 600)"
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    value=${line#*=}
    value=${value%\"}; value=${value#\"}; value=${value%\'}; value=${value#\'}
    case "$line" in
      CLUSTERTRIAGE_URL=*) CLUSTERTRIAGE_URL=$value ;;
      CLUSTERTRIAGE_API_KEY=*) CLUSTERTRIAGE_API_KEY=$value ;;
    esac
  done < "$settings"
fi
export CLUSTERTRIAGE_URL="${CLUSTERTRIAGE_URL:-}" CLUSTERTRIAGE_API_KEY="${CLUSTERTRIAGE_API_KEY:-}"
code=${1:-${SLURM_JOB_EXIT_CODE2:-${SLURM_JOB_EXIT_CODE:-0}}}
case "$code" in 0 | 0:0) exit 0 ;; esac
if [ -z "${CLUSTERTRIAGE_URL:-}" ] || [ -z "${CLUSTERTRIAGE_API_KEY:-}" ]; then
  complain "CLUSTERTRIAGE_URL and CLUSTERTRIAGE_API_KEY are not set (looked in $settings); job ${SLURM_JOB_ID:-?} not reported"
  exit 0
fi
python3 - "$code" <<'PY' || complain "could not report job ${SLURM_JOB_ID:-?} to $CLUSTERTRIAGE_URL"
import datetime, json, os, sys, urllib.request
env = os.environ.get
body = {
    "job_id": env("SLURM_ARRAY_JOB_ID") and f"{env('SLURM_ARRAY_JOB_ID')}_{env('SLURM_ARRAY_TASK_ID')}"
    or env("SLURM_JOB_ID", ""),
    "state": "FAILED",
    "exit_code": sys.argv[1],
    "job_name": env("SLURM_JOB_NAME", ""),
    # Under slurmctld this is the job's host list, for example gpu[01-04]; ClusterTriage expands it.
    "node": env("SLURMD_NODENAME") or env("SLURM_JOB_NODELIST"),
    # Job IDs repeat across clusters, and a requeued job keeps its ID: both keep incidents apart.
    "cluster": env("SLURM_CLUSTER_NAME"),
    "ended_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
}
body = {k: v for k, v in body.items() if v}
request = urllib.request.Request(env("CLUSTERTRIAGE_URL").rstrip("/") + "/v1/webhooks/slurm", json.dumps(body).encode(),
                                 {"Content-Type": "application/json", "X-API-Key": env("CLUSTERTRIAGE_API_KEY")})
urllib.request.urlopen(request, timeout=10).read()
PY
exit 0
