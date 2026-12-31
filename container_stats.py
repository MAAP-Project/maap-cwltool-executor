"""
Record the CPU, memory, disk and network use of the containers cwltool starts.

cwltool writes each container's ID to a *.cid file (--cidfile-dir). This process
watches that directory, follows Docker's live stats for every container, and writes
one container_docker_stats.json for the whole job. HySDS adds that file to
job.job_info.metrics.usage_stats when the job ends.

It also writes _resource_usage.csv, which process_outputs.py publishes with the logs
(dataset cwl-_logs-<timestamp>), so users can see how resource use changed over time.

The layout is the cgroup v1 one that the HySDS dashboards and the MAAP API read.

Usage: container_stats.py <cidfile_dir>    (stop with SIGTERM)
"""

import json
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

import docker

# HySDS reads any file ending in _docker_stats.json. Its triage step copies _* files
# of failed jobs into a subfolder, so a leading "_" would count those jobs twice.
OUTPUT_NAME = "container_docker_stats.json"
# The leading "_" makes HySDS keep this file for failed jobs too
TIMELINE_NAME = "_resource_usage.csv"
# Every column can be charted against time as it is. A blank means "not measured".
TIMELINE_COLUMNS = (
    "time",
    "memory_bytes",  # highest since the previous row
    "memory_limit_bytes",
    # Averages since the previous row
    "cpu_cores",
    "cpu_cores_available",
    "disk_read_bytes_per_sec",
    "disk_write_bytes_per_sec",
    "network_rx_bytes_per_sec",
    "network_tx_bytes_per_sec",
)
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
SCAN_SECONDS = 0.2
SAVE_SECONDS = 10
# Rows get further apart as a job goes on: the MAAP console only shows files under 1 MB.
# This gives about 3,000 rows for a day and 5,500 for 10 days.
TIMELINE_JOB_FRACTION = 1 / 1000
STOP_WAIT_SECONDS = 2
# OpenSearch "long" limit. Docker reports "unlimited" as a larger number, which
# would make OpenSearch reject the job record.
MAX_LONG = 2**63 - 1


def memory_needed(memory):
    """
    Memory the container can't do without, for choosing a machine size.

    Leaves out cache the kernel frees when memory runs short: file contents (active
    and inactive) and file metadata. `docker stats` leaves out only inactive files.
    Shared memory and tmpfs still count, so don't subtract the "file" total here.
    """
    details = memory.get("stats") or {}
    prefix = "total_" if "total_inactive_file" in details else ""  # cgroup v1
    cache = sum(
        details.get(name, 0)
        for name in (f"{prefix}active_file", f"{prefix}inactive_file", "slab_reclaimable")
    )
    return max(memory["usage"] - cache, 0)


class JobStats:
    """Combines the stats samples of all the containers in a job."""

    def __init__(self):
        self._lock = threading.Lock()
        self._last = {}  # container ID -> its latest sample
        self._running = {}  # container ID -> memory in use now
        self._peak_memory = 0
        self._row_memory = None  # peak since the last timeline row, None if no new samples
        self._row_totals = {}
        self._row_time = None
        self._seen = set()
        self._started = None
        self._updated = None

    def container_seen(self, cid):
        with self._lock:
            self._seen.add(cid)
            if self._started is None:
                self._started = time.monotonic()

    def add(self, cid, sample):
        """Add a sample. Docker sends empty ones once a container has exited."""
        memory = sample.get("memory_stats") or {}
        if not memory.get("usage"):
            return
        with self._lock:
            self._last[cid] = sample
            self._running[cid] = memory_needed(memory)
            # Steps can overlap, so the job's peak is the highest combined value
            in_use = sum(self._running.values())
            self._peak_memory = max(self._peak_memory, in_use)
            self._row_memory = max(self._row_memory or 0, in_use)
            self._updated = time.monotonic()

    def container_done(self, cid):
        with self._lock:
            self._running.pop(cid, None)

    def timeline_row(self):
        """Values for TIMELINE_COLUMNS, or None if there is nothing new since the last call."""
        with self._lock:
            if self._row_memory is None:
                return None
            samples = list(self._last.values())
            memory, self._row_memory = self._row_memory, None
            totals = {
                "cpu": sum(s["cpu_stats"]["cpu_usage"].get("total_usage", 0) for s in samples) / 1e9,
                **disk_bytes(samples),
                **network_bytes(samples),
            }
            # Samples are about a second apart, so a shorter time would exaggerate the rates
            seconds = max(self._updated - (self._row_time or self._started), 1)
            rates = {k: (total - self._row_totals.get(k, 0)) / seconds for k, total in totals.items()}
            self._row_totals, self._row_time = totals, self._updated
        limit = max(s["memory_stats"].get("limit", 0) for s in samples)

        def rate(key):
            return round(rates[key]) if key in rates else ""

        return (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            memory,
            limit if 0 < limit <= MAX_LONG else "",
            round(rates["cpu"], 2),
            cores_available(samples) or "",
            rate("Read"),
            rate("Write"),
            rate("rx_bytes"),
            rate("tx_bytes"),
        )

    def result(self):
        """The content of the stats file, or None if nothing was measured."""
        with self._lock:
            if not self._last:
                return None
            samples = list(self._last.values())
            peak = self._peak_memory
            seen = len(self._seen)
            wall_time = int((self._updated - self._started) * 1e9)

        def cpu(key):
            return sum(s["cpu_stats"]["cpu_usage"].get(key, 0) for s in samples)

        # Steps usually run one after another, so their final memory must not be added up
        def memory_detail(*names):
            values = []
            for sample in samples:
                details = sample["memory_stats"].get("stats") or {}
                values.append(next((details[n] for n in names if n in details), 0))
            return max(values)

        cache = memory_detail("file", "cache")
        usage = {
            "usage": max(memory_needed(s["memory_stats"]) for s in samples),
            "max_usage": peak,
        }
        limit = max(s["memory_stats"].get("limit", 0) for s in samples)
        if 0 < limit <= MAX_LONG:
            usage["limit"] = limit

        disk = disk_bytes(samples)
        result = {
            "wall_time": wall_time,
            "user_cpu_time": cpu("usage_in_usermode"),
            "sys_cpu_time": cpu("usage_in_kernelmode"),
            "cgroups": {
                "cpu_stats": {
                    "cpu_usage": {
                        "total_usage": cpu("total_usage"),
                        "usage_in_usermode": cpu("usage_in_usermode"),
                        "usage_in_kernelmode": cpu("usage_in_kernelmode"),
                    }
                },
                "memory_stats": {
                    "cache": cache,
                    "usage": usage,
                    "stats": {
                        "cache": cache,
                        "rss": memory_detail("anon", "rss"),
                    },
                },
                "blkio_stats": {"io_service_bytes_recursive": disk_io(disk)},
            },
            "network": network_bytes(samples),
            "containers_seen": seen,
            "containers_measured": len(samples),
        }
        if cores_available(samples):
            result["cpu_cores_available"] = cores_available(samples)
        if disk:
            # OpenSearch can't add up disk_io()'s entries by operation, but it can these
            result["disk"] = {
                "read_bytes": disk.get("Read", 0),
                "write_bytes": disk.get("Write", 0),
            }
        return result


def cores_available(samples):
    """CPU cores on the machine, or 0 if Docker didn't say."""
    return max(s["cpu_stats"].get("online_cpus", 0) for s in samples)


def network_bytes(samples):
    return {
        direction: sum(
            interface.get(direction, 0)
            for sample in samples
            for interface in (sample.get("networks") or {}).values()
        )
        for direction in ("rx_bytes", "tx_bytes")
    }


def disk_bytes(samples):
    """Bytes by operation, or {} if not measured: rootless Docker may not report disk I/O."""
    totals = {}
    for sample in samples:
        entries = (sample.get("blkio_stats") or {}).get("io_service_bytes_recursive")
        for entry in entries or []:
            op = entry["op"].capitalize()
            if op in ("Read", "Write"):
                totals[op] = totals.get(op, 0) + entry.get("value", 0)
    return totals


def disk_io(totals):
    """
    disk_bytes() as cgroup v1 style entries.

    The MAAP API needs all five entries to exist. An entry without a value means
    "not measured": cgroup v2 has no Sync or Async.
    """
    if totals:
        totals = {**totals, "Total": sum(totals.values())}
    return [
        {"op": op, "value": totals[op]} if op in totals else {"op": op}
        for op in ("Read", "Write", "Sync", "Async", "Total")
    ]


def follow(cid, job, stopping, connect=docker.APIClient):
    """Feed a container's stats to `job` until it exits. Docker sends about one a second."""
    while not stopping.is_set():
        try:
            client = connect()
            # The live stream takes about a second to start, so short steps need this
            job.add(cid, client.stats(cid, stream=False, one_shot=True))
            for sample in client.stats(cid, stream=True, decode=True):
                job.add(cid, sample)
            break
        except docker.errors.NotFound:
            break
        except Exception as e:
            print(f"[container stats] Retrying {cid[:12]}: {e}", flush=True)
            stopping.wait(1)
    job.container_done(cid)


def save(directory, job):
    """Write the file in one step, so HySDS never reads half of it."""
    result = job.result()
    if result is None:
        return
    # The draft's name must not end in _docker_stats.json, or HySDS could read it
    draft = Path(directory, ".container_stats.tmp")
    draft.write_text(json.dumps(result))
    os.replace(draft, Path(directory, OUTPUT_NAME))


def add_timeline_row(directory, job):
    row = job.timeline_row()
    if row is None:
        return
    path = Path(directory, TIMELINE_NAME)
    lines = [row] if path.exists() else [TIMELINE_COLUMNS, row]
    with path.open("a") as f:
        f.write("".join(",".join(map(str, line)) + "\n" for line in lines))


def try_save(directory, job, with_timeline=True):
    try:
        save(directory, job)
        if with_timeline:
            add_timeline_row(directory, job)
    except Exception as e:
        print(f"[container stats] Could not save: {e}", flush=True)


def read_container_id(cidfile):
    """The ID in a cid file, or None if it is unfinished or some other *.cid file."""
    try:
        cid = cidfile.read_text().strip()
    except (OSError, ValueError):
        return None
    return cid if CONTAINER_ID.fullmatch(cid) else None


def collect(directory, stop_requested, follower=follow):
    """Collect until stop_requested() is true."""
    job = JobStats()
    stopping = threading.Event()
    threads = {}
    started = time.monotonic()
    next_save = next_row = started + SAVE_SECONDS
    finished = 0
    while not stop_requested():
        for cidfile in Path(directory).glob("*.cid"):
            cid = read_container_id(cidfile)
            if cid and cid not in threads:
                job.container_seen(cid)
                threads[cid] = threading.Thread(
                    target=follower, args=(cid, job, stopping), daemon=True
                )
                threads[cid].start()
        # Also save when a container finishes, because the outputs are staged soon after
        previously_finished = finished
        finished = sum(not thread.is_alive() for thread in threads.values())
        now = time.monotonic()
        if finished > previously_finished or now >= next_save:
            row_due = finished > previously_finished or now >= next_row
            try_save(directory, job, with_timeline=row_due)
            next_save = now + SAVE_SECONDS
            if row_due:
                next_row = now + max(SAVE_SECONDS, (now - started) * TIMELINE_JOB_FRACTION)
        time.sleep(SCAN_SECONDS)

    stopping.set()
    deadline = time.monotonic() + STOP_WAIT_SECONDS
    for thread in threads.values():
        thread.join(max(0, deadline - time.monotonic()))
    try_save(directory, job)


if __name__ == "__main__":
    # The handler only records the signal. It interrupts the main thread, so taking a
    # lock here (as Event.set() does) could deadlock with that thread.
    signals = []
    signal.signal(signal.SIGTERM, lambda signum, _: signals.append(signum))
    collect(sys.argv[1], lambda: bool(signals))
