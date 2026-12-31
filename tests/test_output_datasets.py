"""Tests for #44: every CWL output key that holds files is published as its own dataset cwl-<key>-<timestamp>."""
import json
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import process_outputs
import stage_out

NAME = re.compile(r"^cwl-(?P<key>.+)-(?P<ts>\d{8}T\d{12})$")
JOB = {"username": "alice", "type": "job-my_algo:main", "tag": "t1"}


def find_dataset_json(work_dir):
    """A copy of hysds.utils.find_dataset_json: how HySDS finds the datasets to publish."""
    for root, dirs, files in os.walk(work_dir, followlinks=True):
        files.sort()
        dirs.sort()
        for file in files:
            match = re.search(r"^(.*)\.dataset\.json$", file)
            if match:
                prod_dir = os.path.join(os.path.dirname(root), match.group(1))
                if prod_dir == root and os.path.exists(prod_dir):
                    yield os.path.join(root, file), prod_dir


def ref(kind, path):
    return {"class": kind, "path": str(path), "location": "file://" + str(path), "basename": Path(path).name}


def f(path, *secondary):
    out = ref("File", path)
    if secondary:
        out["secondaryFiles"] = [ref("File", s) for s in secondary]
    return out


def d(path):
    return ref("Directory", path)


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEFAULT_OUTPUT_BUCKET", "maap-ops-workspace")
    (tmp_path / "_job.json").write_text(json.dumps(JOB))
    (tmp_path / "_context.json").write_text(json.dumps({"job_specification": {"params": []}}))
    (tmp_path / "_stdout.txt").write_text("out")
    (tmp_path / "_stderr.txt").write_text("err")
    return tmp_path


def make(root, *names):
    """Create files (a name ending in / is a directory) under root; returns root."""
    for name in names:
        path = root / name
        if name.endswith("/"):
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
    return root


def publish(job, summary, **kwargs):
    """Run stage_out and process_outputs over a cwltool summary; returns {key: dataset folder}."""
    (job / "cwl_summary.json").write_text(json.dumps(summary))
    result = stage_out.stage_out_outputs("x.cwl", summary_file="cwl_summary.json")
    (job / "so.json").write_text(json.dumps(result))
    assert process_outputs.process_outputs("so.json", **kwargs)
    return datasets(job)


def datasets(job):
    found = {}
    for p in job.iterdir():
        m = NAME.match(p.name)
        if m and p.is_dir():
            found[m["key"]] = p
    return found


def contents(dataset):
    """Entries of a dataset folder, without its metadata files."""
    return sorted(p.name for p in dataset.iterdir() if not re.search(r"\.(dataset|met)\.json$", p.name))


class TestContents:
    """One test per row of the contents table in #44."""

    def test_directory_is_its_contents_with_catalog_at_the_top(self, job):
        make(job, "out/catalog.json", "out/col/item/item.json")
        ds = publish(job, {"res": d(job / "out")})["res"]
        assert contents(ds) == ["catalog.json", "col"]
        assert (ds / "col" / "item" / "item.json").read_text() == "out/col/item/item.json"

    def test_file_is_that_file_only_not_its_parent_folder(self, job):
        make(job, "res/a.txt", "res/other.txt")
        ds = publish(job, {"a": f(job / "res/a.txt")})["a"]
        assert contents(ds) == ["a.txt"]

    def test_file_with_secondary_files(self, job):
        make(job, "a.bam", "a.bam.bai", "unrelated.txt")
        ds = publish(job, {"a": f(job / "a.bam", job / "a.bam.bai")})["a"]
        assert contents(ds) == ["a.bam", "a.bam.bai"]

    def test_list_elements_sharing_a_secondary_file(self, job):
        make(job, "a.tif", "b.tif", "both.aux")
        ds = publish(job, {"t": [f(job / "a.tif", job / "both.aux"), f(job / "b.tif", job / "both.aux")]})["t"]
        assert contents(ds) == ["a.tif", "b.tif", "both.aux"]

    def test_file_list_is_one_entry_per_element(self, job):
        make(job, "x/a.txt", "y/b.txt")
        ds = publish(job, {"fs": [f(job / "x/a.txt"), f(job / "y/b.txt")]})["fs"]
        assert contents(ds) == ["a.txt", "b.txt"]

    def test_directory_list_is_one_folder_per_element(self, job):
        make(job, "s1/catalog.json", "s1/i/i.json", "s2/catalog.json")
        ds = publish(job, {"ds": [d(job / "s1"), d(job / "s2")]})["ds"]
        assert contents(ds) == ["s1", "s2"]
        assert (ds / "s1" / "catalog.json").exists() and (ds / "s1" / "i" / "i.json").exists()

    def test_dataset_is_a_real_folder_holding_links(self, job):
        make(job, "out/catalog.json")
        ds = publish(job, {"res": d(job / "out")})["res"]
        assert not ds.is_symlink() and (ds / "catalog.json").is_symlink()

    def test_hysds_uploads_files_in_subfolders(self, job):
        """osaka lists the files to upload with os.walk, which does not follow linked folders."""
        make(job, "out/catalog.json", "out/col/item/item.json", "s1/catalog.json", "s1/i/i.json", "s2/catalog.json")
        (job / "out/linked").symlink_to(job / "s1")  # a folder link made by the algorithm itself
        found = publish(job, {"res": d(job / "out"), "ds": [d(job / "s1"), d(job / "s2")]})

        def uploaded(ds):
            return sorted(os.path.relpath(os.path.join(root, n), ds) for root, _, files in os.walk(ds)
                          for n in files if not n.startswith("cwl-"))

        assert uploaded(found["res"]) == ["catalog.json", "col/item/item.json", "linked/catalog.json", "linked/i/i.json"]
        assert uploaded(found["ds"]) == ["s1/catalog.json", "s1/i/i.json", "s2/catalog.json"]


class TestWhatIsPublished:
    def test_name_is_cwl_key_timestamp_at_the_job_folder_top(self, job):
        make(job, "deep/er/a.txt")
        publish(job, {"a": f(job / "deep/er/a.txt")})
        assert sorted(p.name.rsplit("-", 1)[0] for p in job.iterdir() if NAME.match(p.name)) == ["cwl-_logs", "cwl-a"]

    def test_all_datasets_share_one_timestamp(self, job):
        make(job, "a.txt", "out/catalog.json")
        found = publish(job, {"a": f(job / "a.txt"), "res": d(job / "out")})
        assert len({NAME.match(p.name)["ts"] for p in found.values()}) == 1 and len(found) == 3

    def test_each_met_json_has_the_job_fields(self, job):
        make(job, "a.txt", "out/catalog.json")
        for key, ds in publish(job, {"a": f(job / "a.txt"), "res": d(job / "out")}).items():
            met = json.loads((ds / f"{ds.name}.met.json").read_text())
            assert {"username", "algorithm_name", "algorithm_version", "tag", "output_bucket",
                    "output_prefix"} <= set(met), key
            assert met["output_bucket"] == "maap-ops-workspace" and met["username"] == "alice"

    def test_single_directory_publishes_the_output_and_the_logs_only(self, job):
        make(job, "out/catalog.json", "out/a.tif")
        found = publish(job, {"res": d(job / "out")})
        assert sorted(found) == ["_logs", "res"]
        assert not any(p.name.startswith("_") for p in (job / "out").iterdir())
        assert not any(p.name.startswith("_") for p in found["res"].iterdir())
        assert contents(found["_logs"]) == ["_stderr.txt", "_stdout.txt"]

    def test_logs_are_found_in_the_logs_dataset_including_the_resource_csv(self, job):
        make(job, "a.txt", "_resource_usage.csv")
        found = publish(job, {"a": f(job / "a.txt")})
        assert contents(found["_logs"]) == ["_resource_usage.csv", "_stderr.txt", "_stdout.txt"]
        assert contents(found["a"]) == ["a.txt"]

    def test_missing_log_file_is_skipped(self, job):
        (job / "_stderr.txt").unlink()
        assert contents(publish(job, {})["_logs"]) == ["_stdout.txt"]

    def test_stac_directory_keeps_stac_metadata_in_met_json(self, job):
        make(job, "out/i/i.json")
        (job / "out/catalog.json").write_text(json.dumps({
            "type": "Catalog", "stac_version": "1.1.0", "id": "c", "description": "d",
            "links": [{"rel": "item", "href": "./i/i.json"}]}))
        (job / "out/i/i.json").write_text(json.dumps({
            "type": "Feature", "stac_version": "1.1.0", "id": "i", "geometry": None,
            "properties": {"datetime": "2026-01-01T00:00:00Z"}, "links": [], "assets": {}}))
        ds = publish(job, {"res": d(job / "out")})["res"]
        assert json.loads((ds / f"{ds.name}.met.json").read_text())["stac_catalog"]["id"] == "c"

    def test_create_item_metadata_still_works(self, job):
        make(job, "out/i/i.json")
        (job / "out/catalog.json").write_text(json.dumps({
            "type": "Catalog", "stac_version": "1.1.0", "id": "c", "description": "d",
            "links": [{"rel": "item", "href": "./i/i.json"}]}))
        (job / "out/i/i.json").write_text(json.dumps({
            "type": "Feature", "stac_version": "1.1.0", "id": "i", "geometry": None, "collection": "col",
            "properties": {"datetime": "2026-01-01T00:00:00Z"}, "links": [], "assets": {}}))
        ds = publish(job, {"res": d(job / "out")}, create_item_metadata=True)["res"]
        assert (ds / "i" / "i.met.json").exists() and (ds / "i" / "i.dataset.json").exists()


class TestNoDataset:
    def test_scalars_only_publishes_just_the_logs(self, job):
        found = publish(job, {"n": 3, "s": "x", "b": True, "l": [1, 2]})
        assert sorted(found) == ["_logs"]

    def test_empty_list_and_null_make_no_dataset_and_no_error(self, job):
        make(job, "a.txt")
        found = publish(job, {"none": [], "opt": None, "a": f(job / "a.txt")})
        assert sorted(found) == ["_logs", "a"]


class TestFailures:
    def test_name_clash_in_a_list_names_the_key_and_the_element(self, job):
        make(job, "x/a.txt", "y/a.txt")
        (job / "cwl_summary.json").write_text(json.dumps({"fs": [f(job / "x/a.txt"), f(job / "y/a.txt")]}))
        (job / "so.json").write_text(json.dumps(stage_out.stage_out_outputs("x.cwl", summary_file="cwl_summary.json")))
        with pytest.raises(process_outputs.DatasetError, match=r"'fs'.*'a.txt'"):
            process_outputs.process_outputs("so.json")
        assert datasets(job) == {}  # nothing half published

    def test_dataset_that_cannot_be_created_fails_the_job(self, job):
        make(job, "a.txt")
        (job / "so.json").write_text(json.dumps({"outputs": [
            {"output_id": "a", "output_type": "File", "paths": [str(job / "gone.txt")]}]}))
        with pytest.raises(process_outputs.DatasetError, match="gone.txt"):
            process_outputs.process_outputs("so.json")

    @pytest.mark.parametrize("value", [
        ref("File", "/nowhere/a.txt"), ref("Directory", "/nowhere/d"), [ref("File", "/nowhere/a.txt")], {"class": "File"},
    ])
    def test_output_that_does_not_exist_fails_instead_of_being_skipped(self, job, value):
        with pytest.raises(FileNotFoundError, match="output 'gone'"):
            publish(job, {"gone": value})
        assert not datasets(job)

    def test_missing_output_target_still_fails(self, job, monkeypatch):
        monkeypatch.delenv("DEFAULT_OUTPUT_BUCKET")
        with pytest.raises(Exception):
            publish(job, {})


class TestHysdsFindsEachDatasetOnce:
    """HySDS walks the job folder following links; every dataset must be found exactly once, with its own files."""

    def check(self, job, keys):
        found = [os.path.basename(prod) for _, prod in find_dataset_json(job)]
        assert sorted(found) == sorted(p.name for p in datasets(job).values())
        assert len(found) == len(set(found)) == keys + 1  # + logs

    def test_every_type_at_once(self, job):
        make(job, "out/catalog.json", "out/col/i/i.json", "a.txt", "a.idx", "s1/catalog.json", "s2/x.txt")
        summary = {"res": d(job / "out"), "a": f(job / "a.txt", job / "a.idx"), "fs": [f(job / "a.txt")],
                   "ds": [d(job / "s1"), d(job / "s2")], "n": 1}
        publish(job, summary)
        self.check(job, 4)

    def test_output_inside_another_output(self, job):
        make(job, "out/col/i/i.json", "out/catalog.json")
        summary = {"res": d(job / "out"), "col": d(job / "out/col"), "item": f(job / "out/col/i/i.json")}
        found = publish(job, summary)
        self.check(job, 3)
        # key B's metadata never lands in A's files
        assert not any(".dataset.json" in p.name or ".met.json" in p.name for p in (job / "out").rglob("*"))
        assert contents(found["res"]) == ["catalog.json", "col"]
        assert contents(found["col"]) == ["i"]

    def test_two_keys_with_the_very_same_folder(self, job):
        make(job, "out/catalog.json")
        found = publish(job, {"a": d(job / "out"), "b": d(job / "out")})
        self.check(job, 2)
        for key in ("a", "b"):
            assert (found[key] / f"{found[key].name}.met.json").exists()
            assert contents(found[key]) == ["catalog.json"]

    def test_the_same_file_in_two_keys(self, job):
        make(job, "a.txt")
        found = publish(job, {"one": f(job / "a.txt"), "many": [f(job / "a.txt")]})
        self.check(job, 2)
        assert contents(found["one"]) == contents(found["many"]) == ["a.txt"]

    def test_output_at_the_job_folder_root(self, job):
        make(job, "a.txt")
        found = publish(job, {"all": d(job)})
        self.check(job, 1)
        assert "a.txt" in contents(found["all"])
        assert not any(NAME.match(n) for n in contents(found["all"]))  # never contains the datasets of this job


class TestFallbackWithoutSummary:
    def test_base_output_directory_is_one_dataset_named_by_its_folder(self, job):
        make(job, "output/a.txt")
        (job / "so.json").write_text(json.dumps({"outputs": [], "primary_output": "output"}))
        assert process_outputs.process_outputs("so.json")
        found = datasets(job)
        assert sorted(found) == ["_logs", "output"] and contents(found["output"]) == ["a.txt"]

    def test_stage_out_without_summary_falls_back_to_the_output_folder(self, job):
        make(job, "output/a.txt")
        assert stage_out.stage_out_outputs("missing.cwl")["primary_output"] == "output"

    def test_stage_out_with_a_summary_never_falls_back(self, job):
        make(job, "output/a.txt")
        (job / "cwl_summary.json").write_text(json.dumps({"n": 1}))
        assert stage_out.stage_out_outputs("x.cwl", summary_file="cwl_summary.json") == {"outputs": []}


class TestStageOutSummary:
    def test_types_paths_and_what_holds_no_files(self, job):
        make(job, "out/catalog.json", "a.txt", "a.idx", "b.txt", "s1/catalog.json")
        summary = {"res": d(job / "out"), "a": f(job / "a.txt", job / "a.idx"),
                   "fs": [f(job / "a.txt"), f(job / "b.txt")], "ds": [d(job / "s1")],
                   "n": 1, "none": [], "opt": None}
        (job / "cwl_summary.json").write_text(json.dumps(summary))
        out = stage_out.parse_cwl_summary("cwl_summary.json")
        assert {k: v["type"] for k, v in out.items()} == {"res": "Directory", "a": "File", "fs": "File[]",
                                                          "ds": "Directory[]"}
        assert out["a"]["paths"] == [str(job / "a.txt"), str(job / "a.idx")]
        assert out["fs"]["paths"] == [str(job / "a.txt"), str(job / "b.txt")]

    def test_stac_hrefs_of_directory_list_elements_resolve_inside_their_own_folder(self, job):
        for name in ("s1", "s2"):
            make(job, f"{name}/i{name}/data.tif")
            (job / name / "catalog.json").write_text(json.dumps({
                "type": "Catalog", "stac_version": "1.1.0", "id": name, "description": "d",
                "links": [{"rel": "item", "href": f"./i{name}/i{name}.json"}]}))
            (job / name / f"i{name}" / f"i{name}.json").write_text(json.dumps({
                "type": "Feature", "stac_version": "1.1.0", "id": f"i{name}", "geometry": None,
                "properties": {"datetime": "2026-01-01T00:00:00Z"}, "links": [],
                "assets": {"d": {"href": f"/stale/tmp/i{name}/data.tif"}}}))
        (job / "cwl_summary.json").write_text(json.dumps({"ds": [d(job / "s1"), d(job / "s2")]}))
        result = stage_out.stage_out_outputs("x.cwl", summary_file="cwl_summary.json")
        assert "stac_metadata" not in result["outputs"][0]  # the dataset needs no STAC metadata for a list
        for name in ("s1", "s2"):
            item = json.loads((job / name / f"i{name}" / f"i{name}.json").read_text())
            assert item["assets"]["d"]["href"] == "data.tif"
