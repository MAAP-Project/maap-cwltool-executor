"""
Workflow outputs: write ``_workflow_outputs.json`` so a job can be a step of a HySDS workflow.

The HySDS job worker reads this file from the job folder root after the job ends, rewrites the File/Directory
paths in it to the s3:// URLs of the published datasets, and hands the result to the workflow engine.
The file is built from the cwltool summary (``cwl_summary.json``): the key is the CWL output id, the value
is what cwltool returned for it.

    {"version": "1.0",
     "outputs": [{"name": "n_items", "value_d": 40},
                 {"name": "status",  "value_s": "ok"},
                 {"name": "partial", "value_b": false},
                 {"name": "items",   "class": "File",
                  "value_s": ["outputs_result-20261230T053020123456/col/b0001/b0001.json", "..."]}]}

File and Directory paths are relative to the job folder and go through the timestamped dataset link that
``process_outputs.py`` creates (``<output_id>-<timestamp>``), because the job worker matches paths as text and
never resolves links.
"""

import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

WORKFLOW_OUTPUTS_FILE = "_workflow_outputs.json"
SCHEMA_VERSION = "1.0"
REF_CLASSES = ("File", "Directory")

# (dataset name, absolute path of the directory the dataset link points to)
Dataset = Tuple[str, str]


class WorkflowOutputsError(RuntimeError):
    """The cwltool outputs cannot be expressed as workflow outputs."""


def is_workflow_job(job_path: str = "_job.json") -> bool:
    """True if HySDS started this job as a workflow step (the engine puts a ``workflow`` key in _job.json)."""
    try:
        with open(job_path) as f:
            return bool(json.load(f).get("workflow"))
    except (OSError, ValueError):
        return False


def _is_ref(value: Any) -> bool:
    return isinstance(value, dict) and value.get("class") in REF_CLASSES


def _local_path(ref: Dict[str, Any]) -> str:
    path = ref.get("path")
    if not path:
        location = ref.get("location", "")
        if location.startswith("file://"):
            path = location[len("file://"):]
    if not path:
        raise WorkflowOutputsError(f"{ref.get('class')} output has neither 'path' nor a file:// 'location': {ref}")
    return path


def dataset_relative_path(path: str, datasets: List[Dataset], job_dir: str = ".") -> str:
    """The path to give HySDS for a local path: through the dataset link, relative to the job folder."""
    target = os.path.abspath(path)
    best = None
    for name, source_dir in datasets:
        source_dir = os.path.abspath(source_dir)
        if target == source_dir or target.startswith(source_dir + os.sep):
            if best is None or len(source_dir) > len(best[1]):
                best = (name, source_dir)
    if best is None:
        raise WorkflowOutputsError(
            f"'{path}' is not inside a published dataset "
            f"(datasets: {[d for _, d in datasets]}); only files and directories inside a dataset can be referenced"
        )
    name, source_dir = best
    link = os.path.join(os.path.dirname(source_dir), name)  # the timestamped link process_outputs.py created
    rel = os.path.relpath(os.path.join(link, os.path.relpath(target, source_dir)), os.path.abspath(job_dir))
    return os.path.normpath(rel)


def _entry(name: str, value: Any, datasets: List[Dataset], job_dir: str) -> Optional[Dict[str, Any]]:
    """One ``outputs`` entry for a cwltool output value, or None when the value is null."""
    if value is None:
        return None
    if isinstance(value, list):
        if any(v is None for v in value):
            raise WorkflowOutputsError(f"output '{name}': a list with a null element cannot be a workflow output")
        if any(isinstance(v, list) for v in value):
            raise WorkflowOutputsError(f"output '{name}': lists inside lists are not supported")
        items = value
    else:
        items = [value]

    if items and all(_is_ref(v) for v in items):
        classes = {v["class"] for v in items}
        if len(classes) > 1:
            raise WorkflowOutputsError(f"output '{name}': a list mixing File and Directory is not supported")
        paths = [dataset_relative_path(_local_path(v), datasets, job_dir) for v in items]
        return {"name": name, "class": classes.pop(), "value_s": paths if isinstance(value, list) else paths[0]}
    if any(isinstance(v, dict) for v in items):
        raise WorkflowOutputsError(f"output '{name}': only File and Directory objects (or scalars) are supported")

    if not items:
        slot = "value_s"  # an empty list says nothing about its type
    elif all(isinstance(v, bool) for v in items):  # before numbers: bool is an int in python
        slot = "value_b"
    elif all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in items):
        slot = "value_d"
    elif all(isinstance(v, str) for v in items):
        slot = "value_s"
    else:
        raise WorkflowOutputsError(f"output '{name}': mixed value types in a list are not supported")
    return {"name": name, slot: value}


def build_workflow_outputs(summary: Dict[str, Any], datasets: List[Dataset], job_dir: str = ".") -> Dict[str, Any]:
    """The ``_workflow_outputs.json`` document for a cwltool summary, keeping cwltool's output order.

    Null outputs (an optional output that was not produced) are left out and reported on stderr: no value slot
    accepts null.
    """
    outputs = []
    for name, value in summary.items():
        entry = _entry(name, value, datasets, job_dir)
        if entry is None:
            print(f"workflow outputs: output '{name}' is null, leaving it out", file=sys.stderr)
            continue
        outputs.append(entry)
    return {"version": SCHEMA_VERSION, "outputs": outputs}


def write_workflow_outputs(summary_path: str, datasets: List[Dataset], job_dir: str = ".") -> str:
    """Write ``<job_dir>/_workflow_outputs.json`` from the cwltool summary. Returns its path."""
    with open(summary_path) as f:
        summary = json.load(f)
    if not isinstance(summary, dict):
        raise WorkflowOutputsError(f"{summary_path} is not a JSON object")
    doc = build_workflow_outputs(summary, datasets, job_dir)
    path = os.path.join(job_dir, WORKFLOW_OUTPUTS_FILE)
    with open(path, "w") as f:
        json.dump(doc, f)
    print(f"Wrote {path}: {len(doc['outputs'])} workflow output(s)")
    return path
