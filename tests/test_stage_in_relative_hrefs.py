"""Tests for #42: stage_in resolves relative asset hrefs against the URL the STAC JSON was loaded from."""
import json
import shutil
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pystac
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import create_inputs
import stage_in
import stage_out
from stage_in import StageInError, _download_single_item, download_stac_assets_from_json, resolve_href


def item_json(assets, item_id="item1", links=None):
    return {"type": "Feature", "stac_version": "1.1.0", "id": item_id, "geometry": {"type": "Point", "coordinates": [0, 0]},
            "bbox": [0, 0, 1, 1], "properties": {"datetime": "2023-01-01T00:00:00Z"}, "links": links or [],
            "assets": {k: {"href": h, "roles": ["data"]} for k, h in assets.items()}}


class FakeS3:
    """boto3 client stand-in: objects are files under a root folder, laid out as <root>/<bucket>/<key>."""

    def __init__(self, root):
        self.root = Path(root)
        self.fetched = []

    def download_file(self, bucket, key, dest):
        self.fetched.append(f"s3://{bucket}/{key}")
        shutil.copyfile(self.root / bucket / key, dest)


class TestResolveHref:
    @pytest.mark.parametrize("href", ["s3://other/x.nc", "https://h/x.nc", "http://h/x.nc", "file:///a/x.nc", "/abs/x.nc"])
    def test_absolute_hrefs_are_unchanged(self, href):
        assert resolve_href(href, "s3://bucket/a/item/item.json") == href
        assert resolve_href(href, None) == href

    @pytest.mark.parametrize("href, expected", [
        ("data/x.nc", "s3://bucket/a/item/data/x.nc"),
        ("./data/x.nc", "s3://bucket/a/item/data/x.nc"),
        ("x.nc", "s3://bucket/a/item/x.nc"),
        ("../other/x.nc", "s3://bucket/a/other/x.nc"),
        ("../../x.nc", "s3://bucket/x.nc"),
        ("a/./b/../x.nc", "s3://bucket/a/item/a/x.nc"),
    ])
    def test_s3_base(self, href, expected):
        assert resolve_href(href, "s3://bucket/a/item/item.json") == expected

    def test_s3_base_without_a_folder(self):
        assert resolve_href("x.nc", "s3://bucket/item.json") == "s3://bucket/x.nc"

    def test_s3_does_not_use_urljoin(self):
        """urljoin leaves a relative href alone for s3://, which is why it is not used."""
        import urllib.parse
        assert urllib.parse.urljoin("s3://b/p/item.json", "data/x.nc") == "data/x.nc"
        assert resolve_href("data/x.nc", "s3://b/p/item.json") == "s3://b/p/data/x.nc"

    def test_s3_href_above_the_bucket_raises(self):
        with pytest.raises(ValueError, match="above the bucket"):
            resolve_href("../../../x.nc", "s3://bucket/a/item/item.json")

    @pytest.mark.parametrize("href, expected", [
        ("data/x.nc", "https://host/a/item/data/x.nc"),
        ("../other/x.nc", "https://host/a/other/x.nc"),
        ("./x.nc", "https://host/a/item/x.nc"),
    ])
    def test_https_base(self, href, expected):
        assert resolve_href(href, "https://host/a/item/item.json") == expected

    def test_local_path_base(self, tmp_path):
        assert resolve_href("data/x.nc", str(tmp_path / "item" / "item.json")) == str(tmp_path / "item" / "data" / "x.nc")
        assert resolve_href("../o/x.nc", str(tmp_path / "item" / "item.json")) == str(tmp_path / "o" / "x.nc")

    def test_file_url_base(self, tmp_path):
        base = (tmp_path / "item" / "item.json").as_uri()
        assert resolve_href("data/x.nc", base) == str(tmp_path / "item" / "data" / "x.nc")

    def test_relative_href_without_a_base_raises(self):
        with pytest.raises(ValueError, match="no URL or path"):
            resolve_href("data/x.nc", None)


class TestDownloadRouting:
    """A relative href is resolved first, then routed on the scheme of the result."""

    @patch("stage_in.boto3")
    def test_s3_item_downloads_the_resolved_object_with_boto3(self, mock_boto3, tmp_path):
        data = item_json({"a": "data/x.nc"})
        _download_single_item(data, str(tmp_path), Mock(), base_url="s3://maap-bucket/a/item/item.json")
        mock_boto3.client.return_value.download_file.assert_called_once_with(
            "maap-bucket", "a/item/data/x.nc", str(tmp_path / "item1" / "a" / "x.nc"))

    @patch("stage_in._get_maap")
    def test_https_item_downloads_the_resolved_url_with_maap(self, mock_get_maap, tmp_path):
        mock_get_maap.return_value.download_granule.return_value = str(tmp_path / "item1" / "a" / "x.nc")
        _download_single_item(item_json({"a": "data/x.nc"}), str(tmp_path), Mock(), base_url="https://host/a/item/item.json")
        kwargs = mock_get_maap.return_value.download_granule.call_args[1]
        assert kwargs["online_access_url"] == "https://host/a/item/data/x.nc"

    def test_local_item_copies_the_file_next_to_the_json(self, tmp_path):
        src = tmp_path / "src" / "item"
        (src / "data").mkdir(parents=True)
        (src / "data" / "x.nc").write_text("payload")
        out = tmp_path / "out"
        _download_single_item(item_json({"a": "data/x.nc"}), str(out), Mock(), base_url=str(src / "item.json"))
        assert (out / "item1" / "a" / "x.nc").read_text() == "payload"

    @patch("stage_in.boto3")
    @patch("stage_in._get_maap")
    def test_absolute_hrefs_behave_as_before(self, mock_get_maap, mock_boto3, tmp_path):
        mock_get_maap.return_value.download_granule.return_value = str(tmp_path / "item1" / "b" / "y.nc")
        data = item_json({"a": "s3://maap-other/k/x.nc", "b": "https://example.com/y.nc"})
        _download_single_item(data, str(tmp_path), Mock(), base_url="s3://maap-bucket/a/item/item.json")
        mock_boto3.client.return_value.download_file.assert_called_once_with(
            "maap-other", "k/x.nc", str(tmp_path / "item1" / "a" / "x.nc"))
        assert mock_get_maap.return_value.download_granule.call_args[1]["online_access_url"] == "https://example.com/y.nc"

    @patch("stage_in._download_asset")
    def test_daac_s3_routing_still_sees_the_absolute_href(self, mock_download, tmp_path):
        """A relative href that resolves to a non-maap bucket goes the DAAC way, with https as fallback."""
        mock_download.side_effect = lambda href, dest, cmr: str(Path(dest) / Path(href).name)
        data = item_json({"a": "x.nc", "b": "https://host/x.nc"})
        _download_single_item(data, str(tmp_path), Mock(), base_url="s3://daac-bucket/p/item.json")
        assert mock_download.call_args_list[0][0][0] == "s3://daac-bucket/p/x.nc"  # DAAC s3 first

    def test_item_json_is_not_changed(self, tmp_path):
        data = item_json({"a": "data/x.nc"})
        before = json.dumps(data, sort_keys=True)
        with patch("stage_in.boto3"):
            _download_single_item(data, str(tmp_path), Mock(), base_url="s3://maap-b/p/item.json")
        assert json.dumps(data, sort_keys=True) == before


class TestNoBase:
    def test_relative_href_without_base_fails_naming_asset_and_href(self, tmp_path):
        data = item_json({"a": "data/x.nc"})
        with patch("stage_in._get_maap") as mock_get_maap:
            with pytest.raises(StageInError, match=r"'a' \(href 'data/x.nc'\)"):
                _download_single_item(data, str(tmp_path), Mock())
        mock_get_maap.return_value.download_granule.assert_not_called()

    def test_fails_even_for_an_asset_that_is_not_required(self, tmp_path):
        data = item_json({"a": "https://h/x.nc"})
        data["assets"]["m"] = {"href": "meta.json", "roles": ["metadata"]}
        with patch("stage_in._get_maap"):
            with pytest.raises(StageInError, match="'m'"):
                _download_single_item(data, str(tmp_path), Mock())

    def test_s3_href_above_the_bucket_fails(self, tmp_path):
        with pytest.raises(StageInError, match="above the bucket"):
            _download_single_item(item_json({"a": "../../../x.nc"}), str(tmp_path), Mock(), base_url="s3://b/p/item.json")


class TestFeatureCollection:
    @patch("stage_in.boto3")
    def test_features_use_the_collection_url(self, mock_boto3, tmp_path):
        fc = {"type": "FeatureCollection", "id": "fc", "features": [item_json({"a": "x.nc"}, "i1"), item_json({"a": "y.nc"}, "i2")]}
        download_stac_assets_from_json(fc, str(tmp_path), base_url="s3://maap-b/p/items.json")
        keys = [c[0][1] for c in mock_boto3.client.return_value.download_file.call_args_list]
        assert keys == ["p/x.nc", "p/y.nc"]

    @patch("stage_in.boto3")
    def test_a_feature_with_an_absolute_self_link_uses_it(self, mock_boto3, tmp_path):
        own = item_json({"a": "x.nc"}, "i1", links=[{"rel": "self", "href": "s3://maap-b/own/i1/i1.json"}])
        fc = {"type": "FeatureCollection", "id": "fc", "features": [own, item_json({"a": "y.nc"}, "i2")]}
        download_stac_assets_from_json(fc, str(tmp_path), base_url="s3://maap-b/p/items.json")
        keys = [c[0][1] for c in mock_boto3.client.return_value.download_file.call_args_list]
        assert keys == ["own/i1/x.nc", "p/y.nc"]

    def test_a_relative_self_link_is_not_a_base(self, tmp_path):
        own = item_json({"a": "x.nc"}, "i1", links=[{"rel": "self", "href": "./i1.json"}])
        fc = {"type": "FeatureCollection", "id": "fc", "features": [own]}
        with pytest.raises(StageInError, match="cannot resolve"):
            download_stac_assets_from_json(fc, str(tmp_path))


class TestEntryPoints:
    @patch("create_inputs.stage_in.download_stac_assets_from_json")
    @patch("create_inputs.load_json_from_uri")
    def test_create_inputs_passes_the_url_the_json_was_loaded_from(self, mock_load, mock_download):
        mock_load.return_value = {"type": "Feature"}
        cwl_input = Mock(id="file:///p.cwl#main/stac", type_="Directory")
        create_inputs.map_inputs_from_context({"stac": "s3://maap-b/p/item/item.json"}, [cwl_input])
        assert mock_download.call_args[1]["base_url"] == "s3://maap-b/p/item/item.json"

    @patch("stage_in.download_stac_assets_from_json")
    def test_main_passes_the_file_path(self, mock_dispatch, tmp_path):
        f = tmp_path / "item.json"
        f.write_text(json.dumps(item_json({})))
        stage_in.main(str(f), str(tmp_path / "out"))
        assert mock_dispatch.call_args[1]["base_url"] == str(f)

    def test_main_stages_a_local_item_with_relative_hrefs(self, tmp_path):
        (tmp_path / "src" / "data").mkdir(parents=True)
        (tmp_path / "src" / "data" / "x.nc").write_text("payload")
        (tmp_path / "src" / "item.json").write_text(json.dumps(item_json({"a": "data/x.nc"})))
        stage_in.main(str(tmp_path / "src" / "item.json"), str(tmp_path / "out"))
        assert (tmp_path / "out" / "item1" / "a" / "x.nc").read_text() == "payload"


def test_round_trip_stage_out_then_stage_in_by_url(tmp_path):
    """An item written by stage_out.py, uploaded with its folder structure, is staged in by URL with every asset."""
    out = tmp_path / "job" / "outputs_result"
    item_dir = out / "col" / "item1"
    item_dir.mkdir(parents=True)
    # the algorithm wrote two assets next to the item and one in a sibling folder, hrefs as pystac leaves them
    (item_dir / "a.nc").write_text("A")
    (item_dir / "sub").mkdir()
    (item_dir / "sub" / "b.nc").write_text("B")
    (out / "col" / "shared").mkdir()
    (out / "col" / "shared" / "c.nc").write_text("C")
    data = item_json({"a": "a.nc", "b": "sub/b.nc", "c": str(out / "col" / "shared" / "c.nc")}, "item1")
    (item_dir / "item1.json").write_text(json.dumps(data))
    (out / "catalog.json").write_text(json.dumps({
        "type": "Catalog", "stac_version": "1.1.0", "id": "cat", "description": "d",
        "links": [{"rel": "item", "href": "./col/item1/item1.json"}]}))
    stage_out.extract_stac_catalog_metadata(str(out / "catalog.json"))
    written = json.loads((item_dir / "item1.json").read_text())
    assert written["assets"]["c"]["href"] == "../shared/c.nc"  # stage_out.py writes '..' hrefs too

    bucket_root = tmp_path / "s3"
    shutil.copytree(out, bucket_root / "maap-test" / "pub" / "key")
    fake = FakeS3(bucket_root)
    url = "s3://maap-test/pub/key/col/item1/item1.json"
    with patch("stage_in.boto3") as mock_boto3:
        mock_boto3.client.return_value = fake
        download_stac_assets_from_json(json.loads((bucket_root / "maap-test/pub/key/col/item1/item1.json").read_text()),
                                       str(tmp_path / "staged"), base_url=url)
    assert sorted(fake.fetched) == ["s3://maap-test/pub/key/col/item1/a.nc", "s3://maap-test/pub/key/col/item1/sub/b.nc",
                                    "s3://maap-test/pub/key/col/shared/c.nc"]
    staged = pystac.Item.from_file(str(tmp_path / "staged" / "item1" / "item1.json"))
    assert {k: (Path(staged.get_self_href()).parent / a.href).read_text() for k, a in staged.assets.items()} == {
        "a": "A", "b": "B", "c": "C"}
