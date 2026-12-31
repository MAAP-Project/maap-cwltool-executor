#!/usr/bin/env python
"""
Process CWL outputs and create HySDS datasets

This script reads the output from stage_out.py and creates one HySDS dataset per CWL output key
that holds files (cwl-<key>-<timestamp>), plus one for the logs (cwl-_logs-<timestamp>).
"""

import sys
import json
import os
import argparse
import shutil
from datetime import datetime, timezone
import hysds_metadata
import workflow_outputs


def create_per_item_metadata(dataset_dir, stac_metadata, job_info, creation_timestamp):
    """
    Create HySDS metadata files for each STAC item

    Args:
        dataset_dir: Path to the dataset directory (the catalog root)
        stac_metadata: STAC metadata dict with items list
        job_info: Job metadata from _job.json
        creation_timestamp: ISO format timestamp string
    """
    if not stac_metadata or 'items' not in stac_metadata:
        return

    for item in stac_metadata['items']:
        item_id = item['id']
        item_dir = os.path.join(dataset_dir, item_id)

        # Ensure item directory exists
        os.makedirs(item_dir, exist_ok=True)

        # Create per-item .met.json (STAC data + job metadata + timestamp)
        item_met = {
            "username": job_info.get("username", "unknown"),
            "algorithm_name": job_info.get("algorithm_name", "unknown"),
            "algorithm_version": job_info.get("algorithm_version", "unknown"),
            "tag": job_info.get("tag", "unknown"),
            "output_bucket": hysds_metadata.validate_output_bucket(job_info.get("output_bucket")),
            "output_prefix": hysds_metadata.validate_output_prefix(job_info.get("output_prefix")),
            "creation_timestamp": creation_timestamp,
            "stac_item": item
        }

        met_path = os.path.join(item_dir, f"{item_id}.met.json")
        with open(met_path, 'w') as f:
            json.dump(item_met, f, indent=2)

        # Create per-item .dataset.json
        item_dataset = {
            "version": "v1.0",
            "dataset_type": item.get("collection", "unknown-collection"),
            "label": item.get("properties", {}).get("title", item_id)
        }

        dataset_path = os.path.join(item_dir, f"{item_id}.dataset.json")
        with open(dataset_path, 'w') as f:
            json.dump(item_dataset, f, indent=2)

        print(f"  Created per-item metadata: {item_id}")


class DatasetError(RuntimeError):
    """A dataset cannot be created; the job fails."""


LOG_FILES = ['_stdout.txt', '_stderr.txt', '_resource_usage.csv']
LOGS_KEY = '_logs'


def dataset_entries(output_info):
    """The (name, local path) pairs a CWL output puts in its dataset.

    A Directory output is its contents, so its catalog.json stays at the top. Every other output
    (File with its secondaryFiles, File[], Directory[]) is one entry per path, under its own name.
    """
    key = output_info['output_id']
    paths = output_info['paths']
    if output_info.get('output_type') == 'Directory':
        entries = [(name, os.path.join(paths[0], name)) for name in sorted(os.listdir(paths[0]))]
    else:
        # dict.fromkeys: list elements may share a secondary file
        entries = [(os.path.basename(p), p) for p in dict.fromkeys(paths)]
    seen = {}
    for name, path in entries:
        if name in seen:
            raise DatasetError(f"output '{key}': two entries are named '{name}' ({seen[name]} and {path}); "
                               f"rename one, a dataset cannot hold both")
        seen[name] = path
    return entries


def log_entries():
    """The log files of the job (the ones that exist), as dataset entries."""
    return [(name, os.path.abspath(name)) for name in LOG_FILES if os.path.exists(name)]


def create_dataset(name, entries, stac_metadata, metadata_timestamp):
    """Create the dataset folder ``name`` in the current (job) folder: real folders holding one link per file.

    HySDS finds a dataset as ``<folder>/<folder name>.dataset.json`` and uploads the files the links point to.
    Its uploader (osaka) silently skips linked folders, so only files are links, at every level. Being a real
    folder, the dataset takes its own metadata files and never leaks them into an output, and several
    datasets can cover the same files.
    """
    dataset_dir = os.path.abspath(name)
    os.makedirs(dataset_dir, exist_ok=True)
    for entry_name, path in entries:
        if not os.path.exists(path):
            raise DatasetError(f"dataset {name}: '{path}' does not exist")
        source, target = os.path.abspath(path), os.path.join(dataset_dir, entry_name)
        if os.path.isdir(source):
            shutil.copytree(source, target, copy_function=os.symlink)  # real folders, one link per file
        else:
            os.symlink(source, target)
    print(f"\nDataset {name}: {len(entries)} entr{'y' if len(entries) == 1 else 'ies'}")
    create_hysds_metadata(dataset_dir, stac_metadata, metadata_timestamp)
    return dataset_dir


def process_outputs(stage_out_result_file, create_item_metadata=False, cwl_summary=None):
    """
    Publish every CWL output key that holds files as its own dataset ``cwl-<key>-<timestamp>``, plus the logs
    as ``cwl-_logs-<timestamp>``, all in the current (job) folder and sharing one timestamp.

    Args:
        stage_out_result_file: Path to JSON file from stage_out.py
        create_item_metadata: Whether to create per-item metadata files (default: False)
        cwl_summary: Path to the cwltool summary, used to write _workflow_outputs.json for a workflow step
    """
    try:
        with open(stage_out_result_file) as f:
            stage_out_result = json.load(f)
    except Exception as e:
        print(f"Error reading stage_out result: {e}")
        return False

    outputs = stage_out_result.get('outputs', [])
    primary_output = stage_out_result.get('primary_output')
    if not outputs and primary_output:
        # No cwltool summary (stage_out.py found the outputs from the CWL file): one directory, named by its folder
        outputs = [{'output_id': os.path.basename(os.path.abspath(primary_output)),
                    'output_type': 'Directory', 'paths': [primary_output]}]

    # One timestamp for the whole job: compact for dataset names, ISO 8601 for metadata/ES
    now = datetime.now(timezone.utc)
    dir_timestamp = now.strftime('%Y%m%dT%H%M%S%f')
    metadata_timestamp = now.strftime('%Y-%m-%dT%H:%M:%S.%fZ')

    # All entries are listed before any dataset folder exists, so an output at the job folder root never contains them
    datasets = [(f"cwl-{o['output_id']}-{dir_timestamp}", dataset_entries(o), o.get('stac_metadata')) for o in outputs]
    datasets.append((f"cwl-{LOGS_KEY}-{dir_timestamp}", log_entries(), None))

    print(f"\nPublishing {len(datasets)} dataset(s)")
    for name, entries, stac_metadata in datasets:
        dataset_dir = create_dataset(name, entries, stac_metadata, metadata_timestamp)
        if stac_metadata and create_item_metadata:
            create_per_item_metadata(dataset_dir, stac_metadata, hysds_metadata.get_job_info(), metadata_timestamp)

    write_workflow_outputs_if_wanted(cwl_summary, {o['output_id']: name for o, (name, _, _) in zip(outputs, datasets)})
    return True


def write_workflow_outputs_if_wanted(cwl_summary, dataset_names):
    """Write _workflow_outputs.json (see workflow_outputs.py) for a workflow step; raises WorkflowOutputsError.

    Never written for a job outside a workflow: writing it, or HySDS reading it, could fail a good job."""
    if not workflow_outputs.is_workflow_job():
        return
    if not cwl_summary or not os.path.exists(cwl_summary):
        return
    workflow_outputs.write_workflow_outputs(cwl_summary, dataset_names)


def create_hysds_metadata(dataset_dir, stac_metadata, creation_timestamp=None):
    """
    Create HySDS metadata files

    Args:
        dataset_dir: Path to dataset directory
        stac_metadata: STAC metadata dict or None
        creation_timestamp: ISO format timestamp (optional)
    """
    # Deliberately not caught: without .met.json (output_bucket/output_prefix) the
    # HySDS publish step fails later with an obscure KeyError, so fail the job here.
    job_info = hysds_metadata.get_job_info()
    hysds_metadata.write_metadata_files(
        dataset_dir=dataset_dir,
        dataset_name=os.path.basename(dataset_dir),
        stac_metadata=stac_metadata,
        job_info=job_info,
        creation_timestamp=creation_timestamp
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(
        description='Process CWL outputs and create HySDS datasets'
    )
    parser.add_argument(
        'stage_out_result_file',
        help='Path to JSON file from stage_out.py'
    )
    parser.add_argument(
        '--create-item-metadata',
        action='store_true',
        default=False,
        help='Create per-item metadata files for STAC items (default: False)'
    )

    parser.add_argument(
        '--cwl-summary',
        default=None,
        help='Path to the cwltool --write-summary JSON; for a workflow step, _workflow_outputs.json is written from it'
    )

    args = parser.parse_args()
    try:
        success = process_outputs(args.stage_out_result_file, args.create_item_metadata,
                                  cwl_summary=args.cwl_summary)
    except (hysds_metadata.OutputTargetError, workflow_outputs.WorkflowOutputsError, DatasetError) as e:
        print(f"FATAL: {e}", file=sys.stderr)
        sys.exit(1)
    sys.exit(0 if success else 1)
