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
from container_stats import JobStats, collect, follow, save

MB = 1024 * 1024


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


def test_peak_memory_excludes_file_cache():
    result = job_with(a=[sample(usage=100 * MB), sample(usage=900 * MB, inactive=700 * MB)]).result()
    assert memory(result)["usage"]["max_usage"] == 200 * MB
    assert memory(result)["cache"] == 700 * MB


def test_cgroup_v1_cache_field_is_used():
    s = sample(usage=100)
    s["memory_stats"]["stats"] = {"total_inactive_file": 40, "inactive_file": 1, "cache": 50, "rss": 60}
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


def test_no_number_is_too_big_for_opensearch():
    result = job_with(a=[sample(limit=2**64 - 1)]).result()
    assert all(int(n) < 2**63 for n in re.findall(r"\d+", json.dumps(result)))
    assert "limit" not in memory(result)["usage"]


def test_no_file_when_nothing_was_measured(tmp_path):
    save(tmp_path, job_with(a=[EXITED]))
    assert list(tmp_path.iterdir()) == []


def test_save_leaves_only_the_file_hysds_reads(tmp_path):
    save(tmp_path, job_with(a=[sample()], b=[EXITED]))
    assert [p.name for p in tmp_path.iterdir()] == ["_docker_stats.json"]
    saved = json.loads((tmp_path / "_docker_stats.json").read_text())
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
    (tmp_path / "1.cid").write_text("abc")
    runner = threading.Thread(target=collect, args=(tmp_path, stopping, lambda cid, job, _: job.add(cid, sample())))
    runner.start()
    try:
        deadline = time.monotonic() + 10
        while not (tmp_path / "_docker_stats.json").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (tmp_path / "_docker_stats.json").exists()
        assert runner.is_alive()
    finally:
        stopping.set()
        runner.join()


@pytest.mark.parametrize("job_exit", [0, 1, 7])
@pytest.mark.parametrize("collector", ["exec sleep 30", "exit 3"])
def test_wrapper_keeps_the_job_exit_code(tmp_path, job_exit, collector):
    """The collector must never change a job's result, even when it crashes."""
    wrapper = (ROOT / "dps_wrapper.sh").read_text()
    block = re.search(r"# Record container resource use.*?trap stop_container_stats EXIT\n", wrapper, re.S).group()
    (tmp_path / "python").write_text(f"#!/bin/bash\n{collector}\n")
    (tmp_path / "python").chmod(0o755)
    script = f"set -ex\nPATH={tmp_path}:$PATH\n{block}\nsleep 0.3\n(exit {job_exit})\n"
    done = subprocess.run(["bash", "-c", script], capture_output=True, timeout=10)
    assert done.returncode == job_exit
