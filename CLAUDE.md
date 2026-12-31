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
  - A `Directory` input URL may be a STAC Item, FeatureCollection or Catalog (a Collection document is handled like a Catalog). For a Catalog, `item` and `child` links are followed (depth first, through child catalogs and collections; other links ignored), each resolved against the document that holds it and read with `create_inputs.load_json_from_uri` (`s3://`, `http(s)`, local path, `file://`). Each item's relative asset hrefs resolve against that item's own URL. Output is a folder with a top-level `catalog.json` and `<item id>/` per item. A document already read is skipped (loops end); an unreadable link (named), a catalog without items, or two different items with the same id fails with `StageInError`.
- **dps_wrapper.sh**: Main execution script that sets up MAAP environment, downloads CWL files from S3, executes cwltool with proper parameters
- **container_stats.py**: Runs in the background during cwltool and records container resource use (see Container Resource Use)
- **stage_out.py**: Discovers actual output paths from CWL output definitions using glob patterns, validates and extracts metadata from STAC catalogs
- **hysds_metadata.py**: Centralizes HySDS metadata creation logic, handles both STAC and non-STAC outputs
- **process_outputs.py**: Processes multiple CWL outputs, creates timestamped HySDS datasets, and generates metadata files directly using hysds_metadata module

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
python stage_in.py --stac-item-filepath <stac_item_or_catalog.json> --output-dir <output_dir>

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
- Don't copy the file into output datasets: HySDS searches the whole job directory and would count it twice.
- `_resource_usage.csv` is the same data over time, for charts in the MAAP console. It is copied into the outputs next to `_stdout.txt`, and HySDS triage keeps it for failed jobs. It gets a row about every 10 seconds (further apart after 3 hours, to stay under the console's 1 MB limit) and when a container finishes. `memory_bytes` is the peak since the previous row; CPU, disk and network are averages since then. A blank was not measured.
- A collector failure never changes the job's exit code.

## CWL Input Types

The system handles three CWL input types:
- **Directory**: URL of a STAC Item, FeatureCollection or Catalog (a job's `catalog.json` output); assets are downloaded and localized
- **File**: Files are referenced by basename, expected to be pre-staged
- **Primitive types**: Passed through as string values

## Workflow Outputs

When HySDS starts a job as a workflow step (`_job.json` has a `workflow` key), `process_outputs.py --cwl-summary` writes `_workflow_outputs.json` at the job folder root, after the datasets exist. `workflow_outputs.py` builds it from `cwl_summary.json`: the CWL output id is the name; strings, numbers and booleans (or lists of them) become `value_s`, `value_d` and `value_b`; `File`, `File[]`, `Directory` and `Directory[]` get `"class"` and paths relative to the job folder.

- Paths go through the timestamped dataset link `<output_id>-<timestamp>`, not the real folder: the job worker matches paths as text and does not resolve links. A path outside every dataset fails the job.
- In a workflow step, a `File` output inside a `Directory` output belongs to that output's dataset and gets no dataset of its own. Outside a workflow it still gets one for its parent folder. A `File` output elsewhere gets one for its parent folder, as before.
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
- **File outputs**: Individual files specified by glob patterns
- **Directory outputs**: 
  - Regular directories copied as-is
  - STAC catalogs validated using pystac library
- **Primitive outputs**: Stored in metadata

### HySDS Dataset Structure

#### Multiple CWL Outputs
The system now supports multiple CWL outputs, creating a separate HySDS dataset for each:

```
CWL with outputs:
  collection1/ (Directory with catalog.json)
  collection2/ (Directory with catalog.json)

Creates datasets:
  collection1-2025-12-16T11:30:00.123456/
  collection2-2025-12-16T11:30:00.123456/
```

#### Single Dataset Structure
Final outputs follow HySDS dataset conventions:
- `<dataset_name>/` directory containing discovered outputs
- `<dataset_name>.dataset.json` with HySDS configuration
- `<dataset_name>.met.json` with job execution and STAC catalog metadata
- Standard output/error logs copied to dataset directory
- STAC catalog files preserved unchanged (if present)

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
   - Discovers all CWL outputs
   - For each Directory output, extracts STAC metadata (if present)
   - Returns JSON with output list and metadata

2. **process_outputs.py**:
   - Processes each output independently
   - Creates timestamped dataset directory for each output
   - Saves STAC metadata as reference file in dataset
   - Reads job metadata from `_job.json` and the output target from `_context.json`
   - Creates `.dataset.json` and `.met.json` using hysds_metadata module directly

3. **Result**:
   - Multiple HySDS datasets (one per CWL output)
   - Each dataset with appropriate HySDS metadata
   - STAC catalogs preserved with complete item inventory in met.json