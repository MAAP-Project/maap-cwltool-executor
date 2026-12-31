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
    """A job folder holding one Directory output 'output' (with a catalog.json and two items), published as dataset
    cwl-result-<TS>, and the datasets map {output id: dataset folder name}."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "output" / "col" / "b0001").mkdir(parents=True)
    (tmp_path / "output" / "col" / "b0002").mkdir()
    (tmp_path / "output" / "catalog.json").write_text("{}")
    (tmp_path / "output" / "col" / "catalog.json").write_text("{}")
    for n in ("b0001", "b0002"):
        (tmp_path / "output" / "col" / n / f"{n}.json").write_text("{}")
    return tmp_path, {"result": f"cwl-result-{TS}", "item": f"cwl-item-{TS}", "items": f"cwl-items-{TS}",
                      "dirs": f"cwl-dirs-{TS}", "day": f"cwl-day-{TS}", "x": f"cwl-x-{TS}", "col": f"cwl-col-{TS}"}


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

    def test_file_is_in_its_own_dataset(self, job):
        tmp, ds = job
        out = build({"day": f(tmp / "output/col/b0001/b0001.json")}, ds)
        assert out == [{"name": "day", "class": "File", "value_s": f"cwl-day-{TS}/b0001.json"}]

    def test_file_list_keeps_order(self, job):
        tmp, ds = job
        files = [f(tmp / "output/col/b0002/b0002.json"), f(tmp / "output/col/b0001/b0001.json")]
        out = build({"items": files}, ds)
        assert out == [{"name": "items", "class": "File",
                        "value_s": [f"cwl-items-{TS}/b0002.json", f"cwl-items-{TS}/b0001.json"]}]

    def test_directory_with_a_catalog_is_its_catalog(self, job):
        tmp, ds = job
        assert build({"result": d(tmp / "output")}, ds) == [
            {"name": "result", "class": "Directory", "value_s": f"cwl-result-{TS}/catalog.json"}]

    def test_directory_without_a_catalog_is_the_dataset_folder(self, job):
        tmp, ds = job
        assert build({"result": d(tmp / "output/col/b0001")}, ds)[0]["value_s"] == f"cwl-result-{TS}"

    def test_directory_list_decides_per_element_and_keeps_order(self, job):
        tmp, ds = job
        dirs = [d(tmp / "output/col/b0002"), d(tmp / "output/col"), d(tmp / "output/col/b0001")]
        out = build({"dirs": dirs}, ds)
        assert out == [{"name": "dirs", "class": "Directory",
                        "value_s": [f"cwl-dirs-{TS}/b0002", f"cwl-dirs-{TS}/col/catalog.json",
                                    f"cwl-dirs-{TS}/b0001"]}]

    def test_location_only_object(self, job):
        tmp, ds = job
        ref = {"class": "File", "location": "file://" + str(tmp / "output/col/b0001/b0001.json")}
        assert build({"day": ref}, ds)[0]["value_s"] == f"cwl-day-{TS}/b0001.json"

    def test_key_that_holds_files_but_has_no_dataset_raises(self, job):
        tmp, _ = job
        with pytest.raises(wo.WorkflowOutputsError, match="not published as a dataset"):
            build({"result": d(tmp / "output")}, {})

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


class TestPathRule:
    """Paths are relative to the job folder and start with the dataset folder of their own key."""

    def test_overlapping_keys_each_use_their_own_dataset(self, job):
        tmp, ds = job
        out = build({"result": d(tmp / "output"), "col": d(tmp / "output/col"),
                     "day": f(tmp / "output/col/b0001/b0001.json")}, ds)
        assert [o["value_s"] for o in out] == [f"cwl-result-{TS}/catalog.json", f"cwl-col-{TS}/catalog.json",
                                               f"cwl-day-{TS}/b0001.json"]

    def test_paths_are_relative_and_inside_the_dataset(self, job):
        tmp, ds = job
        out = build({"result": d(tmp / "output"), "items": [f(tmp / "output/catalog.json")]}, ds)
        for value in (out[0]["value_s"], out[1]["value_s"][0]):
            assert not os.path.isabs(value) and ".." not in value.split("/")
            assert re.match(r"^cwl-\w+-\d{8}T\d{12}/", value)

    def test_document_passes_the_hysds_parser(self, job):
        tmp, ds = job
        summary = {"n_items": 2, "status": "ok", "partial": False, "result": d(tmp / "output"),
                   "items": [f(tmp / "output/col/b0001/b0001.json"), f(tmp / "output/col/b0002/b0002.json")],
                   "day": f(tmp / "output/col/b0001/b0001.json")}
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
            "outputs": [{"name": "item", "class": "File", "value_s": f"cwl-item-{TS}/b0001.json"}]}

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


class TestProcessOutputs:
    """process_outputs.py writes the file after the datasets exist (the datasets themselves: test_process_outputs.py)."""

    @pytest.fixture(autouse=True)
    def target(self, monkeypatch):
        monkeypatch.setenv("DEFAULT_OUTPUT_BUCKET", "maap-ops-workspace")

    def run(self, tmp, summary, workflow=True):
        (tmp / "_job.json").write_text(json.dumps({**JOB, **({"workflow": {"run_id": "r"}} if workflow else {})}))
        (tmp / "_context.json").write_text(json.dumps({"job_specification": {"params": []}}))
        (tmp / "cwl_summary.json").write_text(json.dumps(summary))
        (tmp / "so.json").write_text(json.dumps(stage_out.stage_out_outputs("x.cwl", summary_file="cwl_summary.json")))
        return process_outputs.process_outputs("so.json", cwl_summary="cwl_summary.json")

    def test_every_key_refers_to_its_own_dataset(self, job):
        tmp, _ = job
        item = tmp / "output/col/b0001/b0001.json"
        summary = {"result": d(tmp / "output"), "items": [f(item)], "n": 1}
        assert self.run(tmp, summary)
        names = {p.name.split("-")[1]: p.name for p in tmp.iterdir() if re.match(r"^cwl-.*-\d{8}T\d{12}$", p.name)}
        assert sorted(names) == ["_logs", "items", "result"]
        by_name = {o["name"]: o for o in json.load(open(tmp / "_workflow_outputs.json"))["outputs"]}
        assert by_name["items"]["value_s"] == [f"{names['items']}/b0001.json"]
        assert by_name["result"]["value_s"] == f"{names['result']}/catalog.json"
        assert by_name["n"] == {"name": "n", "value_d": 1}
        assert (tmp / by_name["items"]["value_s"][0]).exists()  # the path resolves through the dataset folder

    def test_not_written_for_a_job_outside_a_workflow(self, job):
        tmp, _ = job
        assert self.run(tmp, {"result": d(tmp / "output")}, workflow=False)
        assert not (tmp / "_workflow_outputs.json").exists()

    def test_no_summary_means_no_file(self, job):
        tmp, _ = job
        (tmp / "_job.json").write_text(json.dumps({**JOB, "workflow": {"run_id": "r"}}))
        (tmp / "_context.json").write_text(json.dumps({"job_specification": {"params": []}}))
        (tmp / "so.json").write_text(json.dumps({"outputs": [], "primary_output": str(tmp / "output")}))
        assert process_outputs.process_outputs("so.json", cwl_summary="missing.json")
        assert not (tmp / "_workflow_outputs.json").exists()

    def test_job_with_only_scalars_still_gets_its_file(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert self.run(tmp_path, {"n": 3, "s": "x", "opt": None, "none": []})
        doc = json.load(open(tmp_path / "_workflow_outputs.json"))
        assert [o["name"] for o in doc["outputs"]] == ["n", "s", "none"]


def test_wrapper_passes_the_summary_to_process_outputs():
    """dps_wrapper.sh runs process_outputs.py after cwltool, with the summary cwltool wrote."""
    lines = (ROOT / "dps_wrapper.sh").read_text().splitlines()
    cmd = next(l for l in lines if "process_outputs.py" in l)
    assert "--cwl-summary ${PWD}/cwl_summary.json" in cmd
    assert lines.index(cmd) > next(i for i, l in enumerate(lines) if l.startswith("cwltool"))
