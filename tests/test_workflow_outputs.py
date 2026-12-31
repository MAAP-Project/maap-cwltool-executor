"""Tests for workflow_outputs.py (#40): _workflow_outputs.json built from the cwltool summary."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import process_outputs
import stage_out
import workflow_outputs as wo

ROOT = Path(__file__).parent.parent
TS = "20261230T053020123456"
JOB = {"username": "alice", "type": "job-my_algo:main", "tag": "t1"}


def f(path):
    """A cwltool File object, as cwltool writes it to the summary."""
    return {"class": "File", "path": str(path), "location": "file://" + str(path), "basename": Path(path).name}


def d(path):
    return {"class": "Directory", "path": str(path), "location": "file://" + str(path), "basename": Path(path).name}


@pytest.fixture
def job(tmp_path, monkeypatch):
    """A job folder holding one Directory output 'output' (dataset link output-<TS>) with an item inside."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "output" / "col" / "b0001").mkdir(parents=True)
    (tmp_path / "output" / "col" / "b0002").mkdir()
    for n in ("b0001", "b0002"):
        (tmp_path / "output" / "col" / n / f"{n}.json").write_text("{}")
    os.symlink(tmp_path / "output", tmp_path / f"output-{TS}")
    return tmp_path, [(f"output-{TS}", str(tmp_path / "output"))]


def build(summary, datasets):
    return wo.build_workflow_outputs(summary, datasets)["outputs"]


def check_like_hysds(doc):
    """Run hysds_commons' parser over the document when it is installed."""
    parser = pytest.importorskip("hysds_commons.workflow_outputs")
    return parser.parse_workflow_outputs(doc)


class TestMapping:
    """One test per row of the mapping table in #40."""

    @pytest.mark.parametrize("value", ["ok", ["a", "b"]])
    def test_string_and_string_list(self, value):
        assert build({"status": value}, []) == [{"name": "status", "value_s": value}]

    @pytest.mark.parametrize("value", [40, 0.93, [1, 2.5], 0])
    def test_numbers_are_value_d(self, value):
        assert build({"n": value}, []) == [{"name": "n", "value_d": value}]

    @pytest.mark.parametrize("value", [True, False, [True, False]])
    def test_booleans_are_value_b_not_value_d(self, value):
        assert build({"flag": value}, []) == [{"name": "flag", "value_b": value}]

    def test_file(self, job):
        tmp, ds = job
        out = build({"day": f(tmp / "output/col/b0001/b0001.json")}, ds)
        assert out == [{"name": "day", "class": "File", "value_s": f"output-{TS}/col/b0001/b0001.json"}]

    def test_file_list_keeps_order(self, job):
        tmp, ds = job
        files = [f(tmp / "output/col/b0002/b0002.json"), f(tmp / "output/col/b0001/b0001.json")]
        out = build({"items": files}, ds)
        assert out == [{"name": "items", "class": "File",
                        "value_s": [f"output-{TS}/col/b0002/b0002.json", f"output-{TS}/col/b0001/b0001.json"]}]

    def test_directory_is_the_dataset_link(self, job):
        tmp, ds = job
        assert build({"result": d(tmp / "output")}, ds) == [
            {"name": "result", "class": "Directory", "value_s": f"output-{TS}"}]

    def test_directory_inside_a_dataset(self, job):
        tmp, ds = job
        out = build({"col": d(tmp / "output/col")}, ds)
        assert out[0]["value_s"] == f"output-{TS}/col"

    def test_directory_list(self, job):
        tmp, ds = job
        out = build({"dirs": [d(tmp / "output/col/b0001"), d(tmp / "output/col/b0002")]}, ds)
        assert out == [{"name": "dirs", "class": "Directory",
                        "value_s": [f"output-{TS}/col/b0001", f"output-{TS}/col/b0002"]}]

    def test_location_only_object(self, job):
        tmp, ds = job
        ref = {"class": "File", "location": "file://" + str(tmp / "output/col/b0001/b0001.json")}
        assert build({"x": ref}, ds)[0]["value_s"] == f"output-{TS}/col/b0001/b0001.json"

    def test_order_of_outputs_follows_the_summary(self):
        names = [o["name"] for o in build({"z": "1", "a": 2, "m": True}, [])]
        assert names == ["z", "a", "m"]

    def test_null_output_is_left_out(self, capsys):
        assert build({"opt": None, "kept": "x"}, []) == [{"name": "kept", "value_s": "x"}]
        assert "'opt' is null" in capsys.readouterr().err

    def test_empty_list_is_an_empty_value_s(self):
        assert build({"none": []}, []) == [{"name": "none", "value_s": []}]

    @pytest.mark.parametrize("value", [[1, "a"], [None, "a"], [["a"]], [{"k": 1}], {"k": 1}])
    def test_unsupported_values_raise(self, value):
        with pytest.raises(wo.WorkflowOutputsError):
            build({"bad": value}, [])

    def test_no_outputs(self):
        assert wo.build_workflow_outputs({}, []) == {"version": "1.0", "outputs": []}


class TestLinkPathRule:
    """Paths go through the timestamped dataset link, relative to the job folder."""

    def test_path_never_uses_the_real_folder_name(self, job):
        tmp, ds = job
        value = build({"i": f(tmp / "output/col/b0001/b0001.json")}, ds)[0]["value_s"]
        assert value.startswith(f"output-{TS}/") and not value.startswith("output/")

    def test_path_is_relative_to_the_job_folder(self, job):
        tmp, ds = job
        value = build({"i": f(tmp / "output/col/b0001/b0001.json")}, ds)[0]["value_s"]
        assert not os.path.isabs(value) and ".." not in value.split("/")

    def test_job_dir_other_than_cwd(self, job, tmp_path_factory):
        tmp, ds = job
        out = wo.build_workflow_outputs({"i": f(tmp / "output/col/b0001/b0001.json")}, ds, job_dir=str(tmp))["outputs"]
        assert out[0]["value_s"] == f"output-{TS}/col/b0001/b0001.json"

    def test_path_outside_every_dataset_raises(self, job):
        tmp, ds = job
        (tmp / "stray.txt").write_text("x")
        with pytest.raises(wo.WorkflowOutputsError, match="not inside a published dataset"):
            build({"s": f(tmp / "stray.txt")}, ds)

    def test_sibling_directory_with_same_prefix_is_not_inside(self, job):
        tmp, ds = job
        (tmp / "output-extra").mkdir()
        (tmp / "output-extra" / "x.json").write_text("{}")
        with pytest.raises(wo.WorkflowOutputsError):
            build({"s": f(tmp / "output-extra/x.json")}, ds)

    def test_document_passes_the_hysds_parser(self, job):
        tmp, ds = job
        summary = {"n_items": 2, "status": "ok", "partial": False, "result": d(tmp / "output"),
                   "items": [f(tmp / "output/col/b0001/b0001.json"), f(tmp / "output/col/b0002/b0002.json")],
                   "day_item": f(tmp / "output/col/b0001/b0001.json")}
        doc = wo.build_workflow_outputs(summary, ds)
        parsed = check_like_hysds(doc)
        assert [p["name"] for p in parsed] == list(summary)


class TestWriteFile:
    def test_writes_the_file_at_the_job_root(self, job):
        tmp, ds = job
        (tmp / "cwl_summary.json").write_text(json.dumps({"item": f(tmp / "output/col/b0001/b0001.json")}))
        path = wo.write_workflow_outputs(str(tmp / "cwl_summary.json"), ds)
        assert path == os.path.join(".", "_workflow_outputs.json")
        assert json.load(open(tmp / "_workflow_outputs.json")) == {
            "version": "1.0",
            "outputs": [{"name": "item", "class": "File", "value_s": f"output-{TS}/col/b0001/b0001.json"}]}

    def test_cwl_without_outputs(self, job):
        tmp, ds = job
        (tmp / "cwl_summary.json").write_text("{}")
        wo.write_workflow_outputs(str(tmp / "cwl_summary.json"), ds)
        assert json.load(open(tmp / "_workflow_outputs.json")) == {"version": "1.0", "outputs": []}

    def test_is_workflow_job(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert wo.is_workflow_job() is False  # no _job.json
        Path("_job.json").write_text(json.dumps(JOB))
        assert wo.is_workflow_job() is False
        Path("_job.json").write_text(json.dumps({**JOB, "workflow": {"run_id": "run-1", "step_id": "s"}}))
        assert wo.is_workflow_job() is True


class TestSummaryParsing:
    """stage_out.parse_cwl_summary used to assume every output is one File or Directory object."""

    def test_non_object_outputs_are_skipped(self, job):
        tmp, _ = job
        summary = {"result": d(tmp / "output"), "n": 3, "s": "x", "b": True, "none": None,
                   "items": [f(tmp / "output/col/b0001/b0001.json")]}
        (tmp / "cwl_summary.json").write_text(json.dumps(summary))
        paths, file_map = stage_out.parse_cwl_summary(str(tmp / "cwl_summary.json"))
        assert list(paths) == ["result"]
        assert file_map["b0001.json"].endswith("b0001/b0001.json")


class TestProcessOutputs:
    """process_outputs.py writes the file after the datasets exist."""

    @pytest.fixture(autouse=True)
    def target(self, monkeypatch):
        monkeypatch.setenv("DEFAULT_OUTPUT_BUCKET", "maap-ops-workspace")

    def run(self, tmp, summary, outputs, workflow=True):
        (tmp / "_job.json").write_text(json.dumps({**JOB, **({"workflow": {"run_id": "r"}} if workflow else {})}))
        (tmp / "_context.json").write_text(json.dumps({"job_specification": {"params": []}}))
        (tmp / "cwl_summary.json").write_text(json.dumps(summary))
        (tmp / "so.json").write_text(json.dumps({"outputs": outputs, "primary_output": outputs[0]["output_dir"]}))
        return process_outputs.process_outputs("so.json", cwl_summary="cwl_summary.json")

    def test_directory_and_nested_files(self, job):
        tmp, _ = job
        item = tmp / "output/col/b0001/b0001.json"
        summary = {"result": d(tmp / "output"), "items": [f(item)], "n": 1}
        outs = [{"output_id": "result", "output_dir": str(tmp / "output"), "output_type": "Directory",
                 "is_directory": True},
                {"output_id": "items", "output_dir": str(item), "output_type": "File", "is_directory": False}]
        assert self.run(tmp, summary, outs)
        datasets = [p.name for p in tmp.iterdir() if re.match(r"^(result|items)-\d{8}T\d{12}$", p.name)]
        assert len(datasets) == 1 and datasets[0].startswith("result-")  # the nested file adds no dataset of its own
        doc = json.load(open(tmp / "_workflow_outputs.json"))
        by_name = {o["name"]: o for o in doc["outputs"]}
        assert by_name["items"]["value_s"] == [f"{datasets[0]}/col/b0001/b0001.json"]
        assert by_name["result"]["value_s"] == datasets[0]
        assert by_name["n"] == {"name": "n", "value_d": 1}

    def test_file_outside_a_directory_output_gets_its_parent_dataset(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "res").mkdir()
        (tmp_path / "res" / "a.txt").write_text("a")
        summary = {"a": f(tmp_path / "res/a.txt")}
        outs = [{"output_id": "a", "output_dir": str(tmp_path / "res/a.txt"), "output_type": "File",
                 "is_directory": False}]
        assert self.run(tmp_path, summary, outs)
        link = next(p.name for p in tmp_path.iterdir() if p.name.startswith("a-"))
        assert json.load(open(tmp_path / "_workflow_outputs.json"))["outputs"] == [
            {"name": "a", "class": "File", "value_s": f"{link}/a.txt"}]

    def test_not_written_for_a_job_outside_a_workflow(self, job):
        tmp, _ = job
        outs = [{"output_id": "result", "output_dir": str(tmp / "output"), "output_type": "Directory",
                 "is_directory": True}]
        assert self.run(tmp, {"result": d(tmp / "output")}, outs, workflow=False)
        assert not (tmp / "_workflow_outputs.json").exists()

    def test_nested_file_keeps_its_own_dataset_outside_a_workflow(self, job):
        tmp, _ = job
        item = tmp / "output/col/b0001/b0001.json"
        outs = [{"output_id": "result", "output_dir": str(tmp / "output"), "output_type": "Directory",
                 "is_directory": True},
                {"output_id": "item", "output_dir": str(item), "output_type": "File", "is_directory": False}]
        assert self.run(tmp, {"result": d(tmp / "output"), "item": f(item)}, outs, workflow=False)
        links = [p for p in tmp.rglob("*") if re.match(r"^(result|item)-\d{8}T\d{12}$", p.name)]
        assert sorted(p.name.split("-")[0] for p in links) == ["item", "result"]

    def test_unmappable_output_does_not_fail_a_job_outside_a_workflow(self, job):
        tmp, _ = job
        (tmp / "stray.txt").write_text("x")
        outs = [{"output_id": "result", "output_dir": str(tmp / "output"), "output_type": "Directory",
                 "is_directory": True}]
        assert self.run(tmp, {"result": d(tmp / "output"), "s": f(tmp / "stray.txt")}, outs, workflow=False)

    def test_no_summary_means_no_file(self, job):
        tmp, _ = job
        outs = [{"output_id": "result", "output_dir": str(tmp / "output"), "output_type": "Directory",
                 "is_directory": True}]
        (tmp / "_job.json").write_text(json.dumps({**JOB, "workflow": {"run_id": "r"}}))
        (tmp / "_context.json").write_text(json.dumps({"job_specification": {"params": []}}))
        (tmp / "so.json").write_text(json.dumps({"outputs": outs, "primary_output": str(tmp / "output")}))
        assert process_outputs.process_outputs("so.json", cwl_summary="missing.json")
        assert not (tmp / "_workflow_outputs.json").exists()

    def test_unmappable_output_fails_the_job(self, job):
        tmp, _ = job
        (tmp / "stray.txt").write_text("x")
        outs = [{"output_id": "result", "output_dir": str(tmp / "output"), "output_type": "Directory",
                 "is_directory": True}]
        with pytest.raises(wo.WorkflowOutputsError):
            self.run(tmp, {"result": d(tmp / "output"), "s": f(tmp / "stray.txt")}, outs)


def test_wrapper_passes_the_summary_to_process_outputs():
    """dps_wrapper.sh runs process_outputs.py after cwltool, with the summary cwltool wrote."""
    lines = (ROOT / "dps_wrapper.sh").read_text().splitlines()
    cmd = next(l for l in lines if "process_outputs.py" in l)
    assert "--cwl-summary ${PWD}/cwl_summary.json" in cmd
    assert lines.index(cmd) > next(i for i, l in enumerate(lines) if l.startswith("cwltool"))
