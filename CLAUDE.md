# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

This repository contains a MAAP CWLTOOL EXECUTOR that executes OGC EO APP package jobs on the MAAP HySDS platform using cwltool. The system processes geospatial data through CWL (Common Workflow Language) workflows, particularly for Sentinel-1 data processing.

## Core Architecture

The system follows a job execution pipeline:

1. **Job Context Processing** (`_context.json`) - Contains HySDS job parameters and specifications
2. **Input Generation** (`create_inputs.py`) - Converts job context to CWL-compatible inputs
3. **Asset Staging** (`stage_in.py`) - Downloads STAC assets using MAAP API
4. **CWL Execution** (`dps_wrapper.sh`) - Runs cwltool with generated inputs
5. **Output Stage-Out** (`stage_out.py`) - Discovers and processes CWL-defined outputs
6. **Dataset Creation** (`process_outputs.py`) - Processes CWL outputs and creates HySDS-compatible datasets

### Key Components

- **create_inputs.py**: Parses CWL files to understand required inputs, maps HySDS job parameters to CWL format, handles STAC item localization for Directory inputs
- **stage_in.py**: Downloads STAC item assets using maap-py library, creates local STAC catalogs with relative paths
  - Relative asset hrefs (as `stage_out.py` writes them) are resolved against the URL or path the STAC JSON was loaded from (`base_url`; `create_inputs.py` passes the item URL, `main()` the file path) before any routing. `s3://` uses `posixpath`, because `urllib.parse.urljoin` leaves a relative href alone for `s3`. A relative href with no base fails with `StageInError` naming the asset. In a FeatureCollection a feature's own absolute `self` link is its base, else the collection's URL.
- **dps_wrapper.sh**: Main execution script that sets up MAAP environment, downloads CWL files from S3, executes cwltool with proper parameters
- **container_stats.py**: Runs in the background during cwltool and records container resource use (see Container Resource Use)
- **stage_out.py**: Finds the outputs that hold files in the cwltool summary (CWL output definitions and globs only when there is no summary), and extracts metadata from STAC catalogs
- **hysds_metadata.py**: Centralizes HySDS metadata creation logic, handles both STAC and non-STAC outputs
- **process_outputs.py**: Publishes each CWL output key that holds files, and the logs, as its own timestamped HySDS dataset, and generates metadata files using the hysds_metadata module

## Dependencies

Core dependencies are defined in `environment.yaml`:
- cwltool==3.1.20250110105449 (specific version for reproducibility)
- cwl_utils==0.35 (for CWL parsing)
- pystac (STAC catalog handling)
- maap-py (MAAP API integration)
- docker (Docker SDK, for container stats)
- pyyaml, nodejs

## Development Commands

The system is primarily designed to run within Docker containers on the HySDS platform. For local development:

```bash
# Build Docker image
docker build -t maap-cwltool-executor -f docker/Dockerfile .

# Test input creation (requires _context.json)
python create_inputs.py <cwl_file_path>

# Test STAC asset staging
python stage_in.py --stac-item-filepath <stac_item.json> --output-dir <output_dir>

# Test output stage-out (discovers CWL-defined outputs)
python stage_out.py <cwl_file_path>
```

## Environment Setup

The system requires MAAP environment variables:
- `MAAP_API_HOST` - MAAP API endpoint
- `DPS_MACHINE_TOKEN` - Authentication token
- `MAAP_PGT` - Proxy granting ticket (obtained dynamically)
- `DEFAULT_OUTPUT_BUCKET` - Default output bucket (e.g. `maap-ops-workspace`); sourced from `/maap-dps.env` alongside `MAAP_API_HOST` and `DPS_MACHINE_TOKEN`. There is no hardcoded fallback. Required only when `_context.json` carries no `output_bucket`.

## Output Target (bucket + prefix)

The API submits `output_bucket` / `output_prefix` as job params. The job spec declares them with `destination: context`, so Mozart merges them into the payload and they arrive as top-level keys of `_context.json` (never `_job.json`; params the job spec does not declare are dropped by Mozart). `hysds_metadata.resolve_output_target()` resolves them:
bucket = `output_bucket` or `$DEFAULT_OUTPUT_BUCKET`; prefix = `output_prefix` or the username (so pre-API-change jobs still work).
Both are always written (non-empty) to every `.met.json`, because HySDS formats the publish location from them and a missing key fails publish.
Failures are loud: unreadable `_job.json` or `_context.json`, missing username, missing default bucket, or an invalid bucket/prefix raise `OutputTargetError`.
`validate_output_target.py` runs first in `dps_wrapper.sh` (before any compute) to fail fast. Local checks only; no bucket probing. Authorization is the API's job.

## Container Resource Use

`dps_wrapper.sh` runs `container_stats.py` in the background. It finds containers through cwltool's `*.cid` files, follows Docker's live stats (about one sample a second), and saves `container_docker_stats.json` every 10 seconds and at the end. HySDS adds it to `job.job_info.metrics.usage_stats`.

- One file per job, with all steps combined, because the MAAP API reads only `usage_stats[0]`.
- The layout is cgroup v1 style because the HySDS dashboards and the MAAP API read those fields. Disk I/O must keep all five entries (Read, Write, Sync, Async, Total); one without a `value` was not measured.
- Use `disk.read_bytes` and `disk.write_bytes` in dashboards: OpenSearch can't total the five entries by operation. `disk` is left out when disk I/O was not measured.
- `max_usage` is for choosing a machine size: the memory a job can't do without. It excludes cache the kernel can free (active and inactive files, file metadata), so it is lower than `docker stats` and older v5 records. Memory-mapped files count as cache; shared memory doesn't.
- Sampling misses memory spikes shorter than about a second, up to the last second of CPU and disk use, and most of the use of steps shorter than a second. Leave headroom when sizing.
- Keep the file name free of a leading `_`: HySDS triage copies `_*` files of failed jobs into a subfolder, and would count them twice.
- Don't put the file into any dataset: HySDS searches the whole job directory and would count it twice.
- `_resource_usage.csv` is the same data over time, for charts in the MAAP console. It is published with `_stdout.txt` in the logs dataset (see HySDS Dataset Structure), and HySDS triage keeps it for failed jobs. It gets a row about every 10 seconds (further apart after 3 hours, to stay under the console's 1 MB limit) and when a container finishes. `memory_bytes` is the peak since the previous row; CPU, disk and network are averages since then. A blank was not measured.
- A collector failure never changes the job's exit code.

## CWL Input Types

The system handles three CWL input types:
- **Directory**: Treated as STAC items, assets are downloaded and localized
- **File**: Files are referenced by basename, expected to be pre-staged
- **Primitive types**: Passed through as string values

## Workflow Outputs

When HySDS starts a job as a workflow step (`_job.json` has a `workflow` key), `process_outputs.py --cwl-summary` writes `_workflow_outputs.json` at the job folder root, after the datasets exist. `workflow_outputs.py` builds it from `cwl_summary.json`: the CWL output id is the name; strings, numbers and booleans (or lists of them) become `value_s`, `value_d` and `value_b`; `File`, `File[]`, `Directory` and `Directory[]` get `"class"` and paths relative to the job folder.

- Each key refers to files in **its own** dataset `cwl-<output_id>-<timestamp>` (see HySDS Dataset Structure), as a path relative to the job folder starting with that folder name: the job worker matches paths as text and does not resolve links. A `File` is `<dataset>/<file name>`.
- A `Directory` with a `catalog.json` at its top is `<dataset>/catalog.json`; one without it is the dataset folder. For `Directory[]` this is decided per element (`<dataset>/<element name>[/catalog.json]`), and list order is kept. A `File[]` element is `<dataset>/<element name>`.
- A key that holds files but has no dataset fails the job. An empty list is written as an empty list (a scatter over it runs no jobs).
- A null output (an optional output that was not produced) is left out, because no value slot accepts null.
- Nothing is written when cwltool fails. Nothing is written for a job outside a workflow, so ordinary jobs cannot fail on it.

## Output Structure

The system now uses CWL-defined outputs with intelligent discovery:

### Stage-Out Process
1. **CWL Output Parsing**: Extracts output definitions from CWL file
2. **Pattern Resolution**: Uses `outputBinding.glob` patterns to find actual files/directories
3. **STAC Validation**: Identifies and validates Directory outputs as STAC catalogs
4. **Fallback Behavior**: Uses default `output` directory when CWL outputs not defined

### Output Types Handled
- **File**: that file, plus its `secondaryFiles`
- **Directory**: its contents (so `catalog.json` stays at the top of the dataset); a STAC catalog is validated with pystac and its metadata goes into `.met.json`
- **File[], Directory[]**: one entry per element, under its own name. Two elements with the same name fail the job. STAC asset hrefs inside each folder are still made relative to their item, but the dataset carries no STAC metadata in `.met.json`
- **String, number, boolean, null and empty-list outputs**: no dataset (they only appear in `_workflow_outputs.json`)

### HySDS Dataset Structure

These rules apply to every job, whether or not it is a workflow step.

- Every output key that holds files is **one dataset**, named `cwl-<output key>-<timestamp>` (`%Y%m%dT%H%M%S%f`), created at the top of the job folder. The timestamp is taken once per job, so all datasets of a job share it. It does not have to be STAC.
- **Overlapping keys are each published in full.** The executor does not check whether one output is inside another or equals another; avoiding duplicate storage is up to the package author.
- **Logs are their own dataset**: `_stdout.txt`, `_stderr.txt` and `_resource_usage.csv` (those that exist) are published once as `cwl-_logs-<timestamp>`, and are never copied into the output folders. It is made for every job, including one with only string or number outputs.
- A dataset that cannot be created fails the job.
- Every dataset, the logs included, has `username`, `algorithm_name`, `algorithm_version`, `tag`, `output_bucket` and `output_prefix` in its `.met.json`: DPS STAC ingestion uses the first `*.met.json` it finds under the job's timestamp folder, which can be the logs' one.
- `datasets.json` on each cluster must recognise `cwl-*` before this executor is deployed, or every job fails to publish.

A dataset is a **real folder** holding real subfolders and one symlink per **file** (`shutil.copytree` with `copy_function=os.symlink`). Never link a folder: the HySDS uploader (osaka) walks without following links, so it uploads linked files but skips linked folders without an error. HySDS finds a dataset as `<folder>/<folder name>.dataset.json` while walking the job folder with `followlinks`, and uploads what the links point to. A real folder keeps the metadata files of one key out of every other key's folder, lets two keys point at the same files, and is found exactly once. Entries of a Directory output are listed before any dataset folder exists, so a Directory output at the job folder root does not contain the datasets.

If there is no cwltool summary and the CWL file gives no outputs, `stage_out.py` falls back to the `output` folder, published like a Directory output named `output`. `dps_wrapper.sh` always passes the summary, so this only happens when `stage_out.py` is run by hand.

```
CWL with outputs:
  collection1 (Directory with catalog.json)
  report      (File)
  tiles       (Directory[])
  n_items     (int)

Creates datasets:
  cwl-collection1-20251216T113000123456/  catalog.json, ...  (collection1's contents)
  cwl-report-20251216T113000123456/       report.pdf
  cwl-tiles-20251216T113000123456/        tile_a/, tile_b/
  cwl-_logs-20251216T113000123456/        _stdout.txt, _stderr.txt, _resource_usage.csv
```

#### Dataset Files
Inside each dataset folder:
- `<dataset_name>.dataset.json` with HySDS configuration
- `<dataset_name>.met.json` with job execution and, for a single STAC Directory, STAC catalog metadata
- the entries described above, unchanged (a STAC catalog's files stay as they are)

#### STAC Catalog Integration

When a CWL output Directory contains a STAC catalog (catalog.json), the system:
1. **Preserves STAC structure**: Catalog, collections, and items remain unchanged
2. **Enhances HySDS metadata**: `.met.json` contains complete STAC inventory
3. **Maintains STAC compliance**: pystac.read_file() still works on output catalogs
4. **Enables discovery**: Full item inventory in `.met.json` for search/indexing

#### Metadata File Schemas

**`.dataset.json`** (HySDS configuration):
```json
{
  "version": "v1.0",
  "stac_enabled": true,        // if STAC output
  "stac_catalog_id": "...",    // if STAC output
  "stac_collections": [...],   // if STAC output
  "total_items": 7,             // if STAC output
  "output_type": "stac_catalog" // if STAC output
}
```

**`.met.json`** (Job metadata + optional STAC inventory):
```json
{
  "username": "...",
  "algorithm_name": "...",
  "algorithm_version": "...",
  "tag": "...",
  "output_bucket": "...",       // always present, non-empty
  "output_prefix": "...",       // always present, non-empty
  "stac_catalog": {             // if STAC output
    "id": "...",
    "description": "...",
    "stac_version": "1.1.0",
    "collections": [
      {
        "id": "...",
        "item_count": 7,
        "items": [
          {
            "id": "item_001",
            "collection": "...",
            "datetime": "...",
            "bbox": [...],
            "assets": {...},
            "properties": {...}
          },
          // ... all items included
        ]
      }
    ]
  }
}
```

### Stage-Out and Dataset Creation Flow

1. **stage_out.py** (`--json-output`):
   - Discovers the outputs that hold files, each as `output_id`, `output_type` (`File`, `Directory`, `File[]`, `Directory[]`) and `paths`
   - For each STAC catalog directory, makes asset hrefs relative to their item; for a single Directory output it also returns the STAC metadata

2. **process_outputs.py**:
   - Takes one timestamp, then creates one dataset folder per output and one for the logs
   - Reads job metadata from `_job.json` and the output target from `_context.json`
   - Creates `.dataset.json` and `.met.json` for each dataset using the hysds_metadata module
   - `--create-item-metadata` also writes a `.met.json` and `.dataset.json` per STAC item of a single Directory output. `dps_wrapper.sh` does not use it
   - For a workflow step, writes `_workflow_outputs.json`
