"""Tests for #46: stage_in accepts the URL of a STAC Catalog as a Directory input."""
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pystac
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import create_inputs
import stage_in
from stage_in import StageInError, download_stac_assets_from_json


def item(item_id, assets):
    return {"type": "Feature", "stac_version": "1.1.0", "id": item_id, "geometry": {"type": "Point", "coordinates": [0, 0]},
            "bbox": [0, 0, 1, 1], "properties": {"datetime": "2023-01-01T00:00:00Z"}, "links": [],
            "assets": {k: {"href": h, "roles": ["data"]} for k, h in assets.items()}}


def container(kind, cid, links):
    doc = {"type": kind, "stac_version": "1.1.0", "id": cid, "description": "d", "links": links}
    if kind == "Collection":
        doc.update(license="proprietary", extent={"spatial": {"bbox": [[0, 0, 1, 1]]}, "temporal": {"interval": [[None, None]]}})
    return doc


def link(rel, href):
    return {"rel": rel, "href": href}


class Store:
    """In-memory stand-in for the STAC documents and the assets behind them, keyed by absolute URL."""

    def __init__(self, docs):
        self.docs = docs
        self.loaded = []
        self.downloaded = []

    def load(self, uri):
        self.loaded.append(uri)
        return self.docs.get(uri)

    def download_asset(self, href, dest_dir, cmr_ref=None):
        self.downloaded.append(href)
        dest = Path(dest_dir) / Path(href).name
        dest.write_text(f"payload of {href}")
        return str(dest)


@pytest.fixture
def run(tmp_path):
    def _run(docs, root_url, **kw):
        store = Store(docs)
        out = tmp_path / "out"
        with patch("create_inputs.load_json_from_uri", store.load), patch("stage_in._download_asset", store.download_asset):
            download_stac_assets_from_json(docs[root_url], str(out), base_url=root_url)
        return store, out
    return _run


def staged_ids(out):
    cat = pystac.Catalog.from_file(str(out / "catalog.json"))
    return sorted(i.id for i in cat.get_items(recursive=True))


class TestSchemes:
    @pytest.mark.parametrize("root, item_href, asset_url", [
        ("s3://test-bucket/job/catalog.json", "./b1/b1.json", "s3://test-bucket/job/b1/x.nc"),
        ("https://example.test/job/catalog.json", "./b1/b1.json", "https://example.test/job/b1/x.nc"),
        ("/data/job/catalog.json", "./b1/b1.json", "/data/job/b1/x.nc"),
        ("file:///data/job/catalog.json", "./b1/b1.json", "/data/job/b1/x.nc"),
    ])
    def test_one_item_with_a_relative_link(self, run, root, item_href, asset_url):
        item_url = stage_in.resolve_href(item_href, root)
        docs = {root: container("Catalog", "root", [link("root", "./catalog.json"), link("item", item_href)]),
                item_url: item("b1", {"data": "x.nc"})}
        store, out = run(docs, root)
        assert staged_ids(out) == ["b1"]
        assert store.downloaded == [asset_url]
        assert (out / "b1" / "data" / "x.nc").exists()

    def test_absolute_item_link_and_absolute_asset_href(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "https://example.test/other/b1.json")]),
                "https://example.test/other/b1.json": item("b1", {"data": "s3://test-bucket/elsewhere/y.nc"})}
        store, out = run(docs, root)
        assert store.downloaded == ["s3://test-bucket/elsewhere/y.nc"]

    def test_a_catalog_on_local_disk_and_items_over_s3(self, run):
        root = "/data/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "s3://test-bucket/p/b1/b1.json")]),
                "s3://test-bucket/p/b1/b1.json": item("b1", {"data": "x.nc"})}
        store, out = run(docs, root)
        assert store.downloaded == ["s3://test-bucket/p/b1/x.nc"]


class TestSeveralItems:
    def test_several_items_each_resolve_against_their_own_url(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "./col/b1/b1.json"), link("item", "./col/b2/b2.json")]),
                "s3://test-bucket/job/col/b1/b1.json": item("b1", {"data": "x.nc"}),
                "s3://test-bucket/job/col/b2/b2.json": item("b2", {"data": "../shared/y.nc"})}
        store, out = run(docs, root)
        assert staged_ids(out) == ["b1", "b2"]
        assert sorted(store.downloaded) == ["s3://test-bucket/job/col/b1/x.nc", "s3://test-bucket/job/col/shared/y.nc"]

    def test_files_with_the_same_name_do_not_overwrite_each_other(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "./a/a.json"), link("item", "./b/b.json")]),
                "s3://test-bucket/job/a/a.json": item("a", {"data": "x.nc"}),
                "s3://test-bucket/job/b/b.json": item("b", {"data": "x.nc"})}
        store, out = run(docs, root)
        assert (out / "a" / "data" / "x.nc").read_text() != (out / "b" / "data" / "x.nc").read_text()

    def test_output_has_a_top_level_catalog_json_with_items_that_resolve_locally(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "./b1/b1.json")]),
                "s3://test-bucket/job/b1/b1.json": item("b1", {"data": "x.nc"})}
        _, out = run(docs, root)
        (i,) = pystac.Catalog.from_file(str(out / "catalog.json")).get_items(recursive=True)
        assert Path(i.assets["data"].get_absolute_href()).read_text().startswith("payload")


class TestNested:
    def test_child_catalog_and_child_collection_are_followed(self, run):
        root = "https://example.test/job/catalog.json"
        docs = {
            root: container("Catalog", "root", [link("child", "./sub/catalog.json"), link("child", "./col/collection.json"),
                                                link("item", "./top/top.json")]),
            "https://example.test/job/sub/catalog.json": container("Catalog", "sub", [link("parent", "../catalog.json"),
                                                                                       link("item", "./s1/s1.json")]),
            "https://example.test/job/sub/s1/s1.json": item("s1", {"data": "x.nc"}),
            "https://example.test/job/col/collection.json": container("Collection", "col", [link("item", "./c1/c1.json"),
                                                                                              link("child", "./deep/catalog.json")]),
            "https://example.test/job/col/c1/c1.json": item("c1", {"data": "x.nc"}),
            "https://example.test/job/col/deep/catalog.json": container("Catalog", "deep", [link("item", "./d1/d1.json")]),
            "https://example.test/job/col/deep/d1/d1.json": item("d1", {"data": "x.nc"}),
            "https://example.test/job/top/top.json": item("top", {"data": "x.nc"}),
        }
        store, out = run(docs, root)
        assert staged_ids(out) == ["c1", "d1", "s1", "top"]
        assert sorted(store.downloaded) == sorted(f"https://example.test/job/{p}/x.nc"
                                                  for p in ["sub/s1", "col/c1", "col/deep/d1", "top"])

    def test_a_collection_as_the_input_is_followed_like_a_catalog(self, run):
        root = "s3://test-bucket/job/collection.json"
        docs = {root: container("Collection", "col", [link("item", "./b1/b1.json")]),
                "s3://test-bucket/job/b1/b1.json": item("b1", {"data": "x.nc"})}
        _, out = run(docs, root)
        assert staged_ids(out) == ["b1"]


class TestIgnoredLinks:
    def test_self_root_parent_and_other_links_are_not_read(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("self", "./catalog.json"), link("root", "./catalog.json"),
                                                    link("parent", "../up.json"), link("license", "./license.json"),
                                                    link("item", "./b1/b1.json")]),
                "s3://test-bucket/job/b1/b1.json": item("b1", {"data": "x.nc"})}
        store, _ = run(docs, root)
        assert store.loaded == ["s3://test-bucket/job/b1/b1.json"]


class TestFailures:
    def test_unreadable_link_names_the_link(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "./gone/gone.json")])}
        with pytest.raises(StageInError, match="s3://test-bucket/job/gone/gone.json"):
            run(docs, root)

    def test_unreadable_link_under_a_child_names_it(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("child", "./sub/catalog.json")]),
                "s3://test-bucket/job/sub/catalog.json": container("Catalog", "sub", [link("item", "./gone.json")])}
        with pytest.raises(StageInError, match="s3://test-bucket/job/sub/gone.json"):
            run(docs, root)

    def test_catalog_with_no_items(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("self", "./catalog.json")])}
        with pytest.raises(StageInError, match="no items"):
            run(docs, root)

    def test_catalog_with_only_an_empty_child(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("child", "./sub/catalog.json")]),
                "s3://test-bucket/job/sub/catalog.json": container("Catalog", "sub", [])}
        with pytest.raises(StageInError, match="no items"):
            run(docs, root)

    def test_link_to_something_that_is_not_stac(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "./x.json")]),
                "s3://test-bucket/job/x.json": {"type": "FeatureCollection", "features": []}}
        with pytest.raises(StageInError, match="FeatureCollection"):
            run(docs, root)

    def test_a_catalog_without_a_base_url_fails_clearly(self, tmp_path):
        with pytest.raises(StageInError, match="loaded from"):
            download_stac_assets_from_json(container("Catalog", "root", [link("item", "./a.json")]), str(tmp_path))

    def test_a_link_above_the_bucket_fails(self, run):
        root = "s3://test-bucket/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "../../a.json")])}
        with pytest.raises(StageInError, match="Cannot resolve link"):
            run(docs, root)

    def test_a_failed_required_asset_names_the_item(self, tmp_path):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "./b1/b1.json")]),
                "s3://test-bucket/job/b1/b1.json": item("b1", {"data": "x.nc"})}
        with patch("create_inputs.load_json_from_uri", Store(docs).load), \
                patch("stage_in._download_asset", side_effect=OSError("boom")):
            with pytest.raises(StageInError, match="Item b1"):
                download_stac_assets_from_json(docs[root], str(tmp_path / "out"), base_url=root)

    def test_two_different_items_with_the_same_id_are_an_error(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "./a/i.json"), link("item", "./b/i.json")]),
                "s3://test-bucket/job/a/i.json": item("same", {"data": "x.nc"}),
                "s3://test-bucket/job/b/i.json": item("same", {"data": "y.nc"})}
        with pytest.raises(StageInError, match=r"a/i.json and s3://test-bucket/job/b/i.json both have id 'same'"):
            run(docs, root)


class TestLoops:
    def test_a_child_linking_back_to_the_root_ends(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("child", "./sub/catalog.json")]),
                "s3://test-bucket/job/sub/catalog.json": container("Catalog", "sub", [link("child", "../catalog.json"),
                                                                                       link("item", "./b1/b1.json")]),
                "s3://test-bucket/job/sub/b1/b1.json": item("b1", {"data": "x.nc"})}
        store, out = run(docs, root)
        assert staged_ids(out) == ["b1"]
        assert store.loaded.count("s3://test-bucket/job/catalog.json") == 0

    def test_two_catalogs_linking_to_each_other_ends(self, run):
        root = "s3://test-bucket/job/a/catalog.json"
        docs = {root: container("Catalog", "a", [link("child", "../b/catalog.json"), link("item", "./i/i.json")]),
                "s3://test-bucket/job/b/catalog.json": container("Catalog", "b", [link("child", "../a/catalog.json")]),
                "s3://test-bucket/job/a/i/i.json": item("i", {"data": "x.nc"})}
        store, out = run(docs, root)
        assert staged_ids(out) == ["i"]

    def test_an_item_linked_twice_is_staged_once(self, run):
        root = "s3://test-bucket/job/catalog.json"
        docs = {root: container("Catalog", "root", [link("item", "./b1/b1.json"), link("child", "./sub/catalog.json")]),
                "s3://test-bucket/job/sub/catalog.json": container("Catalog", "sub", [link("item", "../b1/b1.json")]),
                "s3://test-bucket/job/b1/b1.json": item("b1", {"data": "x.nc"})}
        store, out = run(docs, root)
        assert store.downloaded == ["s3://test-bucket/job/b1/x.nc"]


class TestExistingTypes:
    @pytest.mark.parametrize("doc, target", [
        ({"type": "Feature"}, "download_stac_item_assets_from_json"),
        ({"type": "FeatureCollection"}, "download_stac_collection_assets_from_json"),
        ({"type": "Catalog"}, "download_stac_catalog_assets_from_json"),
    ])
    def test_each_type_goes_to_its_own_function(self, doc, target, tmp_path):
        with patch(f"stage_in.{target}") as mock_target:
            download_stac_assets_from_json(doc, str(tmp_path), base_url="/p/x.json")
        mock_target.assert_called_once()

    def test_unknown_type_is_still_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="Unsupported GeoJSON type: Nope"):
            download_stac_assets_from_json({"type": "Nope"}, str(tmp_path))


class TestLoadJsonFromUri:
    def test_local_path_and_file_url(self, tmp_path):
        f = tmp_path / "c.json"
        f.write_text('{"type": "Catalog"}')
        assert create_inputs.load_json_from_uri(str(f)) == {"type": "Catalog"}
        assert create_inputs.load_json_from_uri(f.as_uri()) == {"type": "Catalog"}

    def test_missing_or_invalid_local_file_returns_none(self, tmp_path):
        (tmp_path / "bad.json").write_text("{nope")
        assert create_inputs.load_json_from_uri(str(tmp_path / "gone.json")) is None
        assert create_inputs.load_json_from_uri(str(tmp_path / "bad.json")) is None


class TestEndToEnd:
    def test_catalog_on_disk_is_staged_in_through_create_inputs(self, tmp_path, monkeypatch):
        src = tmp_path / "job"
        for col, iid, body in [("col", "b0001", "one"), ("col", "b0002", "two")]:
            d = src / col / iid
            d.mkdir(parents=True)
            (d / "data.tif").write_text(body)
            doc = item(iid, {"data": "data.tif"})
            (d / f"{iid}.json").write_text(json.dumps(doc))
        (src / "col" / "collection.json").write_text(json.dumps(
            container("Collection", "col", [link("item", "./b0001/b0001.json"), link("item", "./b0002/b0002.json"),
                                            link("parent", "../catalog.json")])))
        (src / "catalog.json").write_text(json.dumps(
            container("Catalog", "root", [link("self", "./catalog.json"), link("child", "./col/collection.json")])))

        monkeypatch.chdir(tmp_path)
        cwl_input = type("I", (), {"id": "file:///p.cwl#main/indir", "type_": "Directory"})()
        wf = create_inputs.map_inputs_from_context({"indir": str(src / "catalog.json")}, [cwl_input])

        out = Path(wf["indir"]["path"])
        assert out == (tmp_path / "indir").resolve()
        assert staged_ids(out) == ["b0001", "b0002"]
        assert (out / "b0001" / "data" / "data.tif").read_text() == "one"
        assert (out / "b0002" / "data" / "data.tif").read_text() == "two"
