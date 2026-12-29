import csv
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import docker
import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import container_stats
import process_outputs
from container_stats import JobStats, collect, follow, save

MB = 1024 * 1024
CID = "a" * 64


def sample(usage=100 * MB, inactive=0, cpu=10, read=None, write=None, limit=1024 * MB):
    """A cgroup v2 sample, shaped like Docker's /containers/{id}/stats response."""
    entries = None
    if read is not None:
        entries = [{"op": "read", "value": read}, {"op": "write", "value": write}]
    return {
        "cpu_stats": {"cpu_usage": {"total_usage": cpu, "usage_in_usermode": cpu - 2, "usage_in_kernelmode": 2}},
        "memory_stats": {
            "usage": usage,
            "limit": limit,
            "stats": {"inactive_file": inactive, "file": inactive, "anon": usage - inactive},
        },
        "blkio_stats": {"io_service_bytes_recursive": entries},
        "networks": {"eth0": {"rx_bytes": 7, "tx_bytes": 3}},
        "pids_stats": {"current": 1, "limit": 2**64 - 1},
    }


EXITED = {"cpu_stats": {"cpu_usage": {"total_usage": 0}}, "memory_stats": {}}


def job_with(**containers):
    job = JobStats()
    for cid, samples in containers.items():
        job.container_seen(cid)
        for s in samples:
            job.add(cid, s)
        job.container_done(cid)
    return job


def memory(result):
    return result["cgroups"]["memory_stats"]


def io(result):
    return {e["op"]: e.get("value") for e in result["cgroups"]["blkio_stats"]["io_service_bytes_recursive"]}


def test_peak_memory_excludes_cache_the_kernel_can_free():
    s = sample(usage=1000 * MB)
    s["memory_stats"]["stats"] = {
        "anon": 200 * MB, "shmem": 50 * MB, "file": 700 * MB,
        "inactive_file": 400 * MB, "active_file": 250 * MB, "slab_reclaimable": 60 * MB,
    }
    result = job_with(a=[sample(usage=100 * MB), s]).result()
    # Shared memory is part of "file" but can't be freed, so it still counts
    assert memory(result)["usage"]["max_usage"] == 290 * MB
    assert memory(result)["cache"] == 700 * MB


def test_cgroup_v1_cache_field_is_used():
    s = sample(usage=100)
    s["memory_stats"]["stats"] = {"total_inactive_file": 30, "total_active_file": 10, "inactive_file": 1, "cache": 50, "rss": 60}
    result = job_with(a=[s]).result()
    assert memory(result)["usage"]["max_usage"] == 60
    assert memory(result)["stats"] == {"cache": 50, "rss": 60}


def test_empty_sample_after_exit_does_not_erase_totals():
    result = job_with(a=[sample(cpu=500), EXITED]).result()
    assert result["cgroups"]["cpu_stats"]["cpu_usage"]["total_usage"] == 500


def test_steps_in_sequence_add_cpu_but_not_peak_memory():
    result = job_with(a=[sample(100, cpu=10, read=1, write=2)], b=[sample(300, cpu=20, read=3, write=4)]).result()
    assert result["cgroups"]["cpu_stats"]["cpu_usage"]["total_usage"] == 30
    assert memory(result)["usage"]["max_usage"] == 300
    assert memory(result)["usage"]["usage"] == 300
    assert io(result) == {"Read": 4, "Write": 6, "Sync": None, "Async": None, "Total": 10}
    assert result["disk"] == {"read_bytes": 4, "write_bytes": 6}
    assert result["network"] == {"rx_bytes": 14, "tx_bytes": 6}


def test_overlapping_steps_add_peak_memory():
    job = JobStats()
    for cid in "ab":
        job.container_seen(cid)
        job.add(cid, sample(100))
    assert memory(job.result())["usage"]["max_usage"] == 200


def test_missing_disk_io_is_not_reported_as_zero():
    result = job_with(a=[sample()]).result()
    assert io(result) == dict.fromkeys(["Read", "Write", "Sync", "Async", "Total"])
    assert "disk" not in result


def test_measured_disk_io_of_zero_is_reported():
    result = job_with(a=[sample(read=0, write=0)]).result()
    assert result["disk"] == {"read_bytes": 0, "write_bytes": 0}


def test_no_number_is_too_big_for_opensearch():
    result = job_with(a=[sample(limit=2**64 - 1)]).result()
    assert all(int(n) < 2**63 for n in re.findall(r"\d+", json.dumps(result)))
    assert "limit" not in memory(result)["usage"]


def timeline(directory):
    with open(directory / container_stats.TIMELINE_NAME) as f:
        return list(csv.DictReader(f))


def test_timeline_rows_hold_the_peak_and_average_rates_since_the_last_row(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(container_stats.time, "monotonic", lambda: clock[0])
    job = JobStats()
    job.container_seen("a")

    def add(second, usage, cpu_seconds, read):
        clock[0] = 100.0 + second
        job.add("a", sample(usage, cpu=cpu_seconds * 10**9, read=read, write=0))

    add(5, 900, 10, 50)
    add(10, 300, 20, 100)
    container_stats.add_timeline_row(tmp_path, job)
    container_stats.add_timeline_row(tmp_path, job)  # nothing new, so no row
    add(20, 200, 25, 400)
    container_stats.add_timeline_row(tmp_path, job)

    first, second = timeline(tmp_path)
    assert tuple(first) == container_stats.TIMELINE_COLUMNS
    assert (first["memory_bytes"], first["cpu_cores"], first["disk_read_bytes_per_sec"]) == ("900", "2.0", "10")
    assert (second["memory_bytes"], second["cpu_cores"], second["disk_read_bytes_per_sec"]) == ("200", "0.5", "30")
    assert (second["memory_limit_bytes"], second["disk_write_bytes_per_sec"]) == (str(1024 * MB), "0")


def test_timeline_of_a_long_job_fits_in_the_console(tmp_path, monkeypatch):
    """The MAAP console only shows text files under 1 MB."""
    clock = [0.0]
    ten_days = 10 * 24 * 3600
    monkeypatch.setattr(container_stats.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(container_stats.time, "sleep", lambda _: clock.__setitem__(0, clock[0] + 10))
    monkeypatch.setattr(container_stats, "save", lambda *_: None)
    job = JobStats()
    monkeypatch.setattr(container_stats, "JobStats", lambda: job)
    job.container_seen("a")

    def stop_requested():
        job.add("a", sample(cpu=int(clock[0] * 64e9), read=int(clock[0] * 10**10), write=int(clock[0] * 10**10)))
        return clock[0] > ten_days

    collect(tmp_path, stop_requested)
    assert 4000 < len(timeline(tmp_path)) < 7000
    assert (tmp_path / container_stats.TIMELINE_NAME).stat().st_size < 700_000


def test_cores_available_is_reported_only_when_known(tmp_path):
    s = sample()
    assert "cpu_cores_available" not in job_with(a=[s]).result()
    s["cpu_stats"]["online_cpus"] = 4
    job = job_with(a=[s])
    container_stats.add_timeline_row(tmp_path, job)
    assert job.result()["cpu_cores_available"] == 4
    assert timeline(tmp_path)[0]["cpu_cores_available"] == "4"


def test_timeline_leaves_unmeasured_disk_io_blank(tmp_path):
    container_stats.add_timeline_row(tmp_path, job_with(a=[sample()]))
    (row,) = timeline(tmp_path)
    assert row["disk_read_bytes_per_sec"] == row["disk_write_bytes_per_sec"] == ""


def test_timeline_is_complete_as_soon_as_the_container_finishes(tmp_path):
    """The outputs are staged while the collector is still running."""
    stopping = threading.Event()
    (tmp_path / "1.cid").write_text(CID)
    runner = threading.Thread(target=collect, args=(tmp_path, stopping.is_set, lambda cid, job, _: job.add(cid, sample())))
    runner.start()
    try:
        time.sleep(1)  # well under SAVE_SECONDS
        assert len(timeline(tmp_path)) == 1
    finally:
        stopping.set()
        runner.join()
    assert len(timeline(tmp_path)) == 1


def test_timeline_is_kept_for_failed_jobs():
    # HySDS triage copies _* files. It must not look like a stats file, or HySDS would read it.
    assert container_stats.TIMELINE_NAME.startswith("_")
    assert not container_stats.TIMELINE_NAME.endswith("_docker_stats.json")


def test_timeline_is_copied_into_the_outputs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / container_stats.TIMELINE_NAME).write_text("time\n")
    (tmp_path / "out").mkdir()
    process_outputs.copy_logs("out")
    assert (tmp_path / "out" / container_stats.TIMELINE_NAME).exists()


def test_no_file_when_nothing_was_measured(tmp_path):
    container_stats.try_save(tmp_path, job_with(a=[EXITED]))
    assert list(tmp_path.iterdir()) == []


def test_save_leaves_one_file_that_hysds_reads_once(tmp_path):
    save(tmp_path, job_with(a=[sample()], b=[EXITED]))
    (path,) = tmp_path.iterdir()
    assert path.name.endswith("_docker_stats.json")  # what HySDS looks for
    assert not path.name.startswith("_")  # what HySDS triage copies
    saved = json.loads(path.read_text())
    assert (saved["containers_seen"], saved["containers_measured"]) == (2, 1)


class FakeDocker:
    def __init__(self, *results):
        self.results = list(results)

    def __call__(self):
        return self

    def stats(self, cid, stream, **_):
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def test_follow_retries_after_a_docker_error(monkeypatch):
    stopping = threading.Event()
    monkeypatch.setattr(stopping, "wait", lambda _: None)
    job = JobStats()
    job.container_seen("a")
    follow("a", job, stopping, FakeDocker(OSError("blip"), sample(cpu=5), [sample(cpu=9)]))
    assert job.result()["cgroups"]["cpu_stats"]["cpu_usage"]["total_usage"] == 9


def test_follow_stops_when_the_container_is_gone():
    job = JobStats()
    follow("a", job, threading.Event(), FakeDocker(docker.errors.NotFound("gone")))
    assert job.result() is None


def test_collect_saves_while_the_job_is_still_running(tmp_path, monkeypatch):
    monkeypatch.setattr(container_stats, "SAVE_SECONDS", 0.1)
    stopping = threading.Event()
    output = tmp_path / container_stats.OUTPUT_NAME
    (tmp_path / "0.cid").write_bytes(b"\xff\xfe")  # an algorithm output, not a container ID
    (tmp_path / "1.cid").write_text(CID)
    runner = threading.Thread(target=collect, args=(tmp_path, stopping.is_set, lambda cid, job, _: job.add(cid, sample())))
    runner.start()
    try:
        deadline = time.monotonic() + 10
        while not output.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert json.loads(output.read_text())["containers_seen"] == 1
        assert runner.is_alive()
    finally:
        stopping.set()
        runner.join()


@pytest.mark.parametrize("content", [CID[:20], "", "not a container"])
def test_other_cid_files_are_ignored(tmp_path, content):
    path = tmp_path / "x.cid"
    path.write_text(content)
    assert container_stats.read_container_id(path) is None


def test_sigterm_stops_the_collector_cleanly(tmp_path):
    process = subprocess.Popen([sys.executable, ROOT / "container_stats.py", tmp_path])
    try:
        time.sleep(1.5)
        assert process.poll() is None
        process.terminate()
        assert process.wait(timeout=5) == 0
    finally:
        process.kill()


STUCK = "trap '' TERM; while :; do sleep 1; done"


@pytest.mark.parametrize("job_exit, collector", [
    (0, "exec sleep 30"), (1, "exec sleep 30"), (0, "exit 3"), (7, "exit 3"), (0, STUCK), (1, STUCK),
])
def test_wrapper_keeps_the_job_exit_code(tmp_path, job_exit, collector):
    """The collector must never change or hold up a job, even when it crashes or gets stuck."""
    wrapper = (ROOT / "dps_wrapper.sh").read_text()
    block = re.search(r"# Record container resource use.*?trap stop_container_stats EXIT\n", wrapper, re.S).group()
    (tmp_path / "python").write_text(f"#!/bin/bash\n{collector}\n")
    (tmp_path / "python").chmod(0o755)
    script = f"set -ex\nPATH={tmp_path}:$PATH\n{block}\nsleep 0.3\n(exit {job_exit})\n"
    done = subprocess.run(["bash", "-c", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    assert done.returncode == job_exit
