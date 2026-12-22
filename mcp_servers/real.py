"""Real read-only backends: log files, Prometheus, the NVML node agent, Slurm, Kubernetes, git."""

from __future__ import annotations

import asyncio
import errno
import glob
import hashlib
import json
import os
import re
import ssl
import stat
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

import httpx
import yaml

from clustertriage.observability.logging import log
from clustertriage.schemas import ToolItem
from mcp_servers.contract import LogChunk, NotFound, Unavailable
from mcp_servers.series import describe

# Reading logs: at most this much of one file, and of all files of one job together.
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_JOB_BYTES = 64 * 1024 * 1024
MIN_FILE_BYTES = 256 * 1024
CACHED_BYTES = 192 * 1024 * 1024  # whole jobs are kept, the most recently read first
READ_BLOCK = 8 * 1024 * 1024
MAX_FILES = 64  # per job; a 4,000-rank job keeps the first ones, in name order
# Counting the lines before a tail costs a read of everything before it. Per job, at most this much
# is counted; beyond it, line numbers are estimated from the first SAMPLE_BYTES of the file.
COUNT_LIMIT = 1024 * 1024 * 1024
SAMPLE_BYTES = 16 * 1024 * 1024
ESTIMATE_GRID = 4 * 1024 * 1024  # an estimate is made at a multiple of this, then counted forward
CHECKPOINTS = 4096  # files whose line count up to some point is remembered
# File names become part of the evidence a model reads, so a name must not be able to look like
# another evidence line or a tag.
_UNSAFE_NAME = re.compile(r"[\x00-\x1f\x7f|<>\[\]]")
# Files next to the logs that are not logs, and compressed logs, which cannot be read line by line.
NOT_LOGS = (".versions.json", ".gz", ".bz2", ".xz", ".zst", ".zip")


async def run(*argv: str, timeout_s: float = 8.0) -> str:
    """Run a command without a shell. Arguments were already checked by ``safe_id``."""
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except OSError as exc:
        raise Unavailable(f"cannot run {argv[0]}: {exc}") from exc
    try:
        async with asyncio.timeout(timeout_s):
            out, err = await process.communicate()
    except TimeoutError as exc:
        process.kill()
        await process.wait()
        raise Unavailable(f"{argv[0]} timed out") from exc
    if process.returncode:
        message = err.decode(errors="replace").strip()[:300]
        if "invalid job id" in message.lower() or "not found" in message.lower() or "does not exist" in message:
            raise NotFound(message)
        raise Unavailable(f"{argv[0]} failed: {message}")
    return out.decode(errors="replace")


async def get_json(client: httpx.AsyncClient, url: str, params: dict[str, Any] | None = None) -> Any:
    try:
        response = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise Unavailable(type(exc).__name__) from exc
    if response.status_code == 404:
        raise NotFound("no such object")
    if response.status_code >= 500 or response.status_code in (401, 403):
        raise Unavailable(f"HTTP {response.status_code}")
    if response.status_code >= 400:
        raise NotFound(f"bad request: {response.text[:200]}")
    return response.json()


class FileLogs:
    """Log files on a shared disk. ``pattern`` is a glob that contains {job_id}, for example ``*{job_id}*``.

    A file belongs to the job only if the job ID appears in its path as a whole number: job 4813 does
    not match ``slurm-48137.out``. Symbolic links and files outside the folder are refused, because
    users can create them in a shared log folder. Large files are read as their first and last
    lines, since the error that ended a job is usually at the end.
    """

    def __init__(self, root: Path, pattern: str = "*{job_id}*") -> None:
        self.root = root
        self.pattern = pattern
        self._cache: OrderedDict[tuple[Any, ...], dict[str, list[LogChunk]]] = OrderedDict()
        # (device, inode) -> where counting stopped, so a log that grows is only counted from there
        # on. That keeps line numbers the same while a job is still writing, also estimated ones.
        self._checkpoints: OrderedDict[tuple[int, int], Checkpoint] = OrderedDict()
        self._lock = threading.Lock()

    async def files(self, job_id: str) -> dict[str, list[LogChunk]]:
        return await asyncio.to_thread(self._read, job_id)

    def paths(self, job_id: str) -> list[Path]:
        root = self.root.resolve()
        whole = re.compile(rf"(?<![0-9]){re.escape(job_id)}(?![0-9])")
        found = []
        for path in sorted(self.root.glob(self.pattern.format(job_id=glob.escape(job_id)))):
            relative = path.relative_to(self.root).as_posix()
            if (
                not whole.search(relative)
                or _UNSAFE_NAME.search(relative)
                or relative.endswith(NOT_LOGS)
                or path.is_symlink()
                or not path.is_file()
                or not path.resolve().is_relative_to(root)
            ):
                continue
            found.append(path)
        return found

    def _read(self, job_id: str) -> dict[str, list[LogChunk]]:
        if not self.root.is_dir():
            raise Unavailable(f"log folder {self.root} is not mounted")
        paths = self.paths(job_id)
        if not paths:
            raise NotFound(f"no log files for job {job_id}")
        if len(paths) > MAX_FILES:
            log.warning("log_files_skipped", job_id=job_id, files=len(paths), kept=MAX_FILES)
            paths = paths[:MAX_FILES]
        budget = max(MIN_FILE_BYTES, min(MAX_FILE_BYTES, MAX_JOB_BYTES // len(paths)))
        count_limit = COUNT_LIMIT // len(paths)
        # A job's files and their sizes and times: when none changed, the last reading still holds.
        key = (job_id, budget, *(self._signature(p) for p in paths))
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        out: dict[str, list[LogChunk]] = {}
        refused = []
        for path in paths:
            name = path.relative_to(self.root).as_posix()
            try:
                out[name] = self._load(path, budget, count_limit)
            except OSError as exc:  # for example a user's log that only its owner may read
                refused.append(f"{name}: {exc.strerror or type(exc).__name__}")
        if not out:
            raise Unavailable(f"the log files of job {job_id} cannot be read: {'; '.join(refused)[:300]}")
        self._remember(key, out)  # unreadable files too: a chmod changes ctime, and so the key
        return out

    @staticmethod
    def _signature(path: Path) -> tuple[str, int, int, int]:
        try:
            info = path.stat(follow_symlinks=False)
        except OSError:
            return (str(path), -1, -1, -1)
        return (str(path), info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _remember(self, key: tuple[Any, ...], files: dict[str, list[LogChunk]]) -> None:
        with self._lock:
            self._cache[key] = files
            self._cache.move_to_end(key)
            while len(self._cache) > 1 and sum(_size(v) for v in self._cache.values()) > CACHED_BYTES:
                self._cache.popitem(last=False)

    def _load(self, path: Path, budget: int, count_limit: int = COUNT_LIMIT) -> list[LogChunk]:
        # O_NONBLOCK: a file swapped for a named pipe after the checks must not hang the read.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError(errno.EINVAL, "not a regular file")
            identity = (info.st_dev, info.st_ino)
            with self._lock:
                known = self._checkpoints.get(identity)
            if known and (known.offset > info.st_size or known.head != _head_digest(f)):
                known = None  # truncated or replaced: count again from the start
            chunks, reached = read_head_and_tail(f, info.st_size, budget, count_limit, known)
        if reached:
            with self._lock:
                self._checkpoints[identity] = reached
                self._checkpoints.move_to_end(identity)
                while len(self._checkpoints) > CHECKPOINTS:
                    self._checkpoints.popitem(last=False)
        return chunks


def _size(files: dict[str, list[LogChunk]]) -> int:
    return sum(len(chunk.text) for chunks in files.values() for chunk in chunks)


def decode_log(raw: bytes) -> str:
    """Postgres cannot store NUL characters, and a log cut off by a crash often ends in them."""
    return raw.decode(errors="replace").replace("\x00", "")


@dataclass(frozen=True)
class Checkpoint:
    """Lines before byte ``offset`` of a file. ``head`` identifies the file's first bytes."""

    offset: int
    newlines: int
    estimated: bool
    head: bytes


def _head_digest(f: BinaryIO) -> bytes:
    f.seek(0)
    return hashlib.sha256(f.read(4096)).digest()


def _count_newlines(f: BinaryIO, start: int, stop: int) -> tuple[int, int]:
    """Newlines between two byte offsets, and how many bytes were read."""
    f.seek(start)
    newlines = position = 0
    while start + position < stop:
        block = f.read(min(READ_BLOCK, stop - start - position))
        if not block:
            break
        newlines += block.count(b"\n")
        position += len(block)
    return newlines, position


def read_head_and_tail(
    f: BinaryIO, size: int, budget: int, count_limit: int = COUNT_LIMIT, known: Checkpoint | None = None
) -> tuple[list[LogChunk], Checkpoint | None]:
    """The whole file if it fits in ``budget`` bytes, else its first and last whole lines.

    Also returns how far the lines were counted, for the next read of the same file to start from."""
    if size <= budget:
        f.seek(0)
        return [LogChunk(1, decode_log(f.read(size)))], None
    f.seek(0)
    head = f.read(budget // 8)
    head = head[: head.rfind(b"\n") + 1]  # whole lines only
    tail_start = size - (budget - budget // 8)
    f.seek(tail_start)
    tail = f.read(size - tail_start)
    cut = tail.find(b"\n") + 1  # drop the partial line at the start
    start = known if known and known.offset <= tail_start else Checkpoint(0, 0, False, b"")
    if tail_start - start.offset <= count_limit:  # count from where the last read stopped
        more, _ = _count_newlines(f, start.offset, tail_start)
        newlines, estimated = start.newlines + more, start.estimated
    else:
        # Too much to count: estimate the lines before a grid point from a fixed sample at the start
        # of the file, and count exactly from there. Later reads go on counting from this point, so
        # the numbers stay put while the job keeps writing.
        sample, sampled = _count_newlines(f, 0, min(SAMPLE_BYTES, size))
        grid = tail_start // ESTIMATE_GRID * ESTIMATE_GRID
        more, _ = _count_newlines(f, grid, tail_start)
        newlines, estimated = round(sample * grid / max(sampled, 1)) + more, True
    chunks = [LogChunk(1, decode_log(head))] if head else []
    chunks.append(LogChunk(newlines + (2 if cut else 1), decode_log(tail[cut:]), estimated))
    return chunks, Checkpoint(tail_start, newlines, estimated, _head_digest(f))


class Prometheus:
    def __init__(self, base_url: str, client: httpx.AsyncClient) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = client

    async def query_range(self, promql: str, start: str | None, end: str | None, step: str) -> list[ToolItem]:
        finish = datetime.fromisoformat(end) if end else datetime.now(UTC)
        begin = datetime.fromisoformat(start) if start else finish - timedelta(hours=1)
        params = {"query": promql, "start": begin.timestamp(), "end": finish.timestamp(), "step": step}
        body = await get_json(self.client, f"{self.base_url}/api/v1/query_range", params)
        out = []
        for series in body["data"]["result"]:
            values = [float(v) for _t, v in series["values"] if v not in ("NaN", "+Inf", "-Inf")]
            if values:
                out.append(describe(series["metric"], values, step))
        return out

    async def instant(self, promql: str) -> list[ToolItem]:
        body = await get_json(self.client, f"{self.base_url}/api/v1/query", {"query": promql})
        if body["data"]["resultType"] == "scalar":
            return [describe({"__name__": promql[:80]}, [float(body["data"]["result"][1])])]
        return [describe(s["metric"], [float(s["value"][1])]) for s in body["data"]["result"]]


class NodeAgentNvml:
    """Asks the small HTTP agent that runs on every GPU node (see node_agent.py)."""

    def __init__(self, client: httpx.AsyncClient, url: str = "http://{node}:9410") -> None:
        self.client = client
        self.url = url

    async def events(self, node: str, what: str, gpu: int | None, start: str | None, end: str | None) -> list[str]:
        params = {k: v for k, v in {"gpu": gpu, "start": start, "end": end}.items() if v is not None}
        rows = await get_json(self.client, f"{self.url.format(node=node)}/{what}", params)
        return [" ".join(f"{k}={v}" for k, v in row.items()) for row in rows]


class Slurm:
    """``prefix`` is usually empty, or ("ssh", "login-node") when the server runs off the cluster."""

    FIELDS = "JobID,JobName,State,ExitCode,DerivedExitCode,Elapsed,Timelimit,NodeList,AllocTRES,MaxRSS,Reason"

    def __init__(self, prefix: tuple[str, ...] = ()) -> None:
        self.prefix = prefix

    async def sacct(self, job_id: str) -> dict[str, str]:
        out = await run(*self.prefix, "sacct", "-j", job_id, "--parsable2", f"--format={self.FIELDS}")
        header, *rows = out.strip().splitlines() or [""]
        if not rows:
            raise NotFound(f"no accounting record for {job_id}")
        names = header.split("|")
        fields = {}
        for row in rows[:6]:
            values = dict(zip(names, row.split("|"), strict=False))
            step = values.pop("JobID", "job")
            fields[step] = " ".join(f"{k}={v}" for k, v in values.items() if v)
        return fields

    async def job_script(self, job_id: str) -> str:
        return await run(*self.prefix, "scontrol", "write", "batch_script", job_id, "-")

    async def node_state(self, node: str) -> dict[str, str]:
        out = await run(*self.prefix, "scontrol", "show", "node", node, "--oneliner")
        pairs = dict(token.split("=", 1) for token in out.split() if "=" in token)
        wanted = (
            "NodeName",
            "State",
            "Gres",
            "GresUsed",
            "CPULoad",
            "CPUTot",
            "RealMemory",
            "FreeMem",
            "Reason",
        )
        return {k: pairs[k] for k in wanted if k in pairs}


class Kubernetes:
    """Plain REST calls with the pod's own read-only service account."""

    ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")

    def __init__(self, client: httpx.AsyncClient, base_url: str = "https://kubernetes.default.svc") -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")

    @classmethod
    def in_cluster(cls) -> Kubernetes:
        context = ssl.create_default_context(cafile=str(cls.ACCOUNT / "ca.crt"))

        async def add_token(request: httpx.Request) -> None:
            token = (cls.ACCOUNT / "token").read_text().strip()  # the kubelet rotates this file
            request.headers["Authorization"] = f"Bearer {token}"

        return cls(httpx.AsyncClient(verify=context, timeout=8, event_hooks={"request": [add_token]}))

    async def get_pod(self, namespace: str, pod: str) -> str:
        body = await get_json(self.client, f"{self.base_url}/api/v1/namespaces/{namespace}/pods/{pod}")
        return yaml.safe_dump(strip_pod(body), sort_keys=False, width=200)

    async def events(self, namespace: str, pod: str) -> list[str]:
        params = {"fieldSelector": f"involvedObject.name={pod}"}
        body = await get_json(self.client, f"{self.base_url}/api/v1/namespaces/{namespace}/events", params)
        return [
            f"{e.get('lastTimestamp')} {e.get('type')} {e.get('reason')} x{e.get('count', 1)}: {e.get('message')}"
            for e in body.get("items", [])
        ]

    async def logs(self, namespace: str, pod: str) -> str:
        url = f"{self.base_url}/api/v1/namespaces/{namespace}/pods/{pod}/log"
        try:
            response = await self.client.get(url, params={"tailLines": 400})
        except httpx.HTTPError as exc:
            raise Unavailable(type(exc).__name__) from exc
        if response.status_code >= 400:
            raise NotFound(f"HTTP {response.status_code}")
        return response.text


def strip_pod(body: dict[str, Any]) -> dict[str, Any]:
    """Keep what matters for triage. Environment values can be secrets, so only their names stay."""
    keep = ("name", "image", "command", "args", "resources", "volumeMounts")
    containers = [
        {k: c[k] for k in keep if k in c} | {"env": [e["name"] for e in c.get("env", [])]}
        for c in body["spec"].get("containers", [])
    ]
    spec = {k: body["spec"][k] for k in ("nodeName", "restartPolicy", "volumes") if k in body["spec"]}
    status = body.get("status", {})
    return {
        "metadata": {"name": body["metadata"]["name"], "labels": body["metadata"].get("labels", {})},
        "spec": spec | {"containers": containers},
        "status": {k: status[k] for k in ("phase", "reason", "message", "containerStatuses") if k in status},
    }


class LocalGit:
    def __init__(self, root: Path) -> None:
        self.root = root

    async def read_file(self, repo: str, ref: str, path: str) -> str:
        return await run("git", "-C", str(self.root / repo), "show", f"{ref}:{path}")

    async def diff(self, repo: str, ref_a: str, ref_b: str) -> str:
        return await run("git", "-C", str(self.root / repo), "diff", "--no-ext-diff", ref_a, ref_b, "--")


class FileEnv:
    """Versions written by the Slurm prolog (deploy/slurm/record-env.sh) as <job_id>.versions.json."""

    def __init__(self, root: Path) -> None:
        self.root = root

    async def versions(self, job_id: str) -> dict[str, str]:
        path = self.root / f"{job_id}.versions.json"
        if path.is_symlink() or not path.is_file():
            raise NotFound(f"no versions were recorded for job {job_id}")
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "rb") as f:
                values = json.loads(f.read(1024 * 1024))
        except OSError as exc:
            raise Unavailable(f"cannot read {path.name}: {exc.strerror or type(exc).__name__}") from exc
        except ValueError as exc:
            raise NotFound(f"{path.name} is not valid JSON") from exc
        if not isinstance(values, dict):
            raise NotFound(f"{path.name} is not a JSON object")
        return {str(k): str(v) for k, v in values.items()}
