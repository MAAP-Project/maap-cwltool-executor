import logging
import os
import sys
import json
import glob
import pathlib
import argparse
from typing import List, Dict, Any, Optional
from cwl_utils.parser import load_document_by_uri
from cwl_utils.parser.cwl_v1_2 import CommandLineTool, CommandOutputParameter
from pystac import Catalog, Item, Collection
import urllib.parse
import pystac

# Configure logging to stderr
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format='%(levelname)s - %(message)s'
)

LOGGER = logging.getLogger(__name__)

# Flag to control output verbosity in JSON mode
_JSON_OUTPUT_MODE = False


def extract_stac_catalog_metadata(catalog_path: str, file_map: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    # Initialize catalog_data dictionary
    catalog_data = {}

    try:
        catalog_dir = os.path.dirname(catalog_path)
        # Read and parse the STAC catalog
        with open(catalog_path, 'r') as f:
            catalog_dict = json.loads(f.read())
        catalog = Catalog.from_dict(catalog_dict)
        LOGGER.info(f"Successfully parsed STAC catalog: {catalog.id}")

        # Populate catalog metadata
        catalog_data['id'] = catalog.id
        catalog_data['description'] = catalog.description or ''
        catalog_data['stac_object_type'] = catalog.STAC_OBJECT_TYPE
        catalog_data['catalog_path'] = catalog_path

        # If this is a collection, extract extent and other metadata
        if hasattr(catalog, 'extent'):
            catalog_data['extent'] = {
                'spatial': {'bbox': catalog.extent.spatial.bboxes} if catalog.extent.spatial else {},
                'temporal': {'interval': catalog.extent.temporal.intervals} if catalog.extent.temporal else {}
            }

        if hasattr(catalog, 'keywords'):
            catalog_data['keywords'] = catalog.keywords or []

        if hasattr(catalog, 'license'):
            catalog_data['license'] = catalog.license or ''

        # Validate STAC version is >= 1.1.0
        stac_version = catalog_dict.get('stac_version', '0.0.0')
        if not stac_version:
            raise ValueError("STAC catalog missing version information")

        # Parse version string to compare (e.g. "1.1.0" -> [1, 1, 0])
        try:
            version_parts = [int(x) for x in stac_version.split('.')]
            required_parts = [1, 0, 0]  # Version 1.1.0

            # Compare version parts
            if version_parts < required_parts:
                raise ValueError(f"STAC version {stac_version} is not supported. Required: >= 1.1.0")

            LOGGER.info(f"STAC version validation passed: {stac_version}")

        except ValueError as ve:
            if "not supported" in str(ve):
                raise ve
            raise ValueError(f"Invalid STAC version format '{stac_version}'. Expected format: X.Y.Z")

        # Extract STAC Items from the catalog (including items from collections)
        item_links = []

        # Get all child links from catalog
        all_links = [k for k in catalog.get_links() if k.rel in ['item', 'child', 'collection'] and not k.target.startswith('http')]

        LOGGER.info(f"Found {len(all_links)} total eligible links in catalog")
        for each in all_links:
            if os.path.isabs(each.target):
                continue
            each.target = os.path.join(catalog_dir, each.target)
        for link in all_links:
            # Check if link exists locally
            if not os.path.exists(link.target):
                LOGGER.warning(f"Local link file not found: {link.target}")
                continue

            # Handle different link types
            if link.rel == 'item':
                # Direct item link
                item_links.append(link)
                LOGGER.info(f"Found item link: {link.target}")
            elif link.rel == 'child' or link.rel == 'collection':
                # Collection link - read collection and extract items
                try:
                    collection = Collection.from_file(link.target)
                    collection_item_links = list(collection.get_item_links())
                    collection_folder = os.path.dirname(link.target)
                    temp_item_links = [k for k in collection.get_links() if k.rel in ['item'] and not k.target.startswith('http')]
                    for each in temp_item_links:
                        if os.path.isabs(each.target):
                            continue
                        each.target = os.path.join(collection_folder, each.target)
                    item_links.extend(temp_item_links)
                    LOGGER.info(f"Found collection '{collection.id}' with {len(collection_item_links)} items: {link.target}")
                except Exception as e:
                    LOGGER.warning(f"Failed to process collection link '{link.target}': {str(e)}")
                    continue
            else:
                # Other link types - log and ignore
                LOGGER.info(f"Ignoring link of type '{link.rel}': {link.target}")

        LOGGER.info(f"Total STAC Items to process: {len(item_links)}")
        conversion_results = []
        items = []  # List to store item metadata for catalog_data
        seen_item_ids = set()  # Track seen item IDs to deduplicate

        # Process each STAC Item
        for item_link in item_links:
            item = None
            try:
                item = Item.from_file(item_link.target)

                LOGGER.info(f"Processing STAC Item: {item.id}")

                # Skip duplicate items (same item referenced via multiple links)
                if item.id in seen_item_ids:
                    LOGGER.info(f"Skipping duplicate item: {item.id}")
                    continue

                seen_item_ids.add(item.id)

                # Build item metadata for catalog_data (before any modifications)
                item_metadata = {
                    'id': item.id,
                    'collection': item.collection_id,
                    'datetime': item.datetime.isoformat() if item.datetime else None,
                    'bbox': item.bbox,
                    'assets': {}
                }

                # Extract asset info for catalog_data
                for asset_name, asset in item.assets.items():
                    item_metadata['assets'][asset_name] = {
                        'href': asset.href,
                        'type': asset.media_type
                    }

                # Extract key properties
                item_metadata['properties'] = item.properties or {}

                # Add to items list
                items.append(item_metadata)

                # Get the directory where the original item.json is located
                original_item_dir = os.path.dirname(item_link.target)

                # Update each asset's href to be relative to the item.json's own directory
                for asset_key, asset in item.assets.items():
                    original_href = asset.href

                    # Skip absolute URLs (http/https)
                    if original_href.startswith(('http://', 'https://')):
                        LOGGER.info(f"  Skipping remote asset: {original_href}")
                        continue

                    # Resolve the asset's absolute path
                    basename = os.path.basename(original_href)
                    if file_map and basename in file_map:
                        # Use exact path from cwltool summary listing (no stale temp paths)
                        actual_path = file_map[basename]
                        LOGGER.info(f"  Resolved '{asset_key}' via summary map: {actual_path}")
                    elif os.path.isabs(original_href):
                        # Fallback: use absolute path as-is
                        actual_path = original_href
                    else:
                        # Fallback: resolve relative path from original item.json location
                        actual_path = os.path.abspath(
                            os.path.join(original_item_dir, original_href)
                        )

                    # Calculate relative path from item.json's own directory
                    asset.href = os.path.relpath(actual_path, original_item_dir)
                    LOGGER.info(f"  Updated asset '{asset_key}': {original_href} -> {asset.href}")

                # Write corrected hrefs back to item.json on disk
                with open(item_link.target, 'w') as f:
                    json.dump(item.to_dict(), f, indent=2)

                conversion_results.append({
                    "item_id": item.id,
                    "status": "success",
                    "item_dir": original_item_dir
                })

            except Exception as item_error:
                item_id = item.id if item is not None else item_link.target
                error_msg = f"Failed to process STAC Item '{item_id}': {str(item_error)}"
                LOGGER.exception(f"ERROR: {error_msg}")
                conversion_results.append({
                    "item_id": item_id,
                    "status": "error",
                    "error": error_msg
                })
                continue

        # Summary of conversion results
        successful = len([r for r in conversion_results if r["status"] == "success"])
        failed = len([r for r in conversion_results if r["status"] == "error"])

        LOGGER.info(f"\nConversion Summary:")
        LOGGER.info(f"  Total Items: {len(item_links)}")
        LOGGER.info(f"  Successful: {successful}")
        LOGGER.info(f"  Failed: {failed}")

        if failed > 0:
            LOGGER.warning("\nFailed Items:")
            for result in conversion_results:
                if result["status"] == "error":
                    LOGGER.warning(f"  - {result['item_id']}: {result['error']}")

        # Add items list and count to catalog_data
        catalog_data['items'] = items
        catalog_data['item_count'] = len(items)

        # Return both catalog_data and conversion_results
        return {
            'catalog_data': catalog_data,
            'conversion_results': conversion_results
        }

    except Exception as catalog_error:
        error_msg = f"Failed to process STAC catalog: {str(catalog_error)}"
        LOGGER.exception(f"ERROR: {error_msg}")
        raise RuntimeError(error_msg)


def get_id_from_uri(uri):
    """Extract ID from CWL URI fragment"""
    fragment = urllib.parse.urlparse(uri).fragment
    return os.path.basename(fragment)


def parse_cwl_outputs(cwl_file_path: str) -> List[CommandOutputParameter]:
    """
    Parse CWL file and extract output definitions

    Args:
        cwl_file_path (str): Path to the CWL file

    Returns:
        List of CommandOutputParameter objects
    """
    LOGGER.info(f"Parsing CWL outputs from: {cwl_file_path}")

    try:
        # Load the CWL document
        uri = str(pathlib.Path(cwl_file_path).resolve().as_uri()) if not cwl_file_path.startswith("file://") else cwl_file_path
        cwl_object = load_document_by_uri(uri)

        if isinstance(cwl_object, CommandLineTool):
            if not cwl_object.outputs:
                LOGGER.info("No outputs defined in CWL file")
                return []

            LOGGER.info(f"Found {len(cwl_object.outputs)} output(s) in CWL:")
            for output in cwl_object.outputs:
                output_id = get_id_from_uri(output.id)
                LOGGER.info(f"  - {output_id}: {output.type_}")

            return cwl_object.outputs
        else:
            LOGGER.error(f"CWL document is not a CommandLineTool (type: {type(cwl_object).__name__})")
            return []

    except Exception as e:
        LOGGER.error(f"Error parsing CWL file: {e}")
        return []


def resolve_output_paths(cwl_outputs: List[CommandOutputParameter]) -> Dict[str, Dict[str, Any]]:
    """
    Resolve actual output file/directory paths using CWL output definitions

    Args:
        cwl_outputs: List of CWL output parameters

    Returns:
        Dictionary mapping output names to their resolved paths and metadata
    """
    output_paths = {}

    for output in cwl_outputs:
        output_id = get_id_from_uri(output.id)
        output_type = output.type_

        # Default glob pattern if not specified
        glob_pattern = output_id

        # Extract glob pattern from outputBinding if available
        if hasattr(output, 'outputBinding') and output.outputBinding:
            if hasattr(output.outputBinding, 'glob') and output.outputBinding.glob:
                glob_pattern = output.outputBinding.glob

        LOGGER.info(f"Resolving output '{output_id}' with pattern '{glob_pattern}'")

        # Find matching files/directories
        matches = glob.glob(glob_pattern)

        if matches:
            # Take the first match (or could handle multiple matches differently)
            resolved_path = matches[0]
            LOGGER.info(f"  Found: {resolved_path}")

            output_paths[output_id] = {
                'path': resolved_path,
                'type': output_type,
                'glob': glob_pattern,
                'is_directory': os.path.isdir(resolved_path)
            }
        else:
            LOGGER.warning(f"  No files found matching pattern '{glob_pattern}'")

    return output_paths


def _collect_files_from_listing(listing: list) -> Dict[str, str]:
    """Recursively build {basename: absolute_path} from a cwltool listing."""
    file_map = {}
    for entry in listing or []:
        if entry.get('class') == 'File' and entry.get('path'):
            file_map[entry['basename']] = entry['path']
        elif entry.get('class') == 'Directory':
            file_map.update(_collect_files_from_listing(entry.get('listing', [])))
    return file_map


def parse_cwl_summary(summary_file_path: str) -> tuple:
    """
    Parse cwltool --write-summary JSON output to extract output paths and a file map.

    Replaces the need for parse_cwl_outputs() + resolve_output_paths() when
    the cwltool summary is available.

    Args:
        summary_file_path: Path to the cwltool summary JSON file

    Returns:
        Tuple of (output_paths, file_map):
        - output_paths: Dict mapping output IDs to their resolved paths and metadata:
          {output_id: {'path': str, 'type': str, 'is_directory': bool}}
        - file_map: Dict mapping basename to absolute path for all files in listing:
          {basename: absolute_path}
    """
    LOGGER.info(f"Parsing cwltool summary: {summary_file_path}")

    with open(summary_file_path, 'r') as f:
        summary = json.load(f)

    output_paths = {}

    for output_id, output_data in summary.items():
        if not isinstance(output_data, dict):
            # strings, numbers, booleans, lists and nulls are not files: they are only workflow outputs
            LOGGER.info(f"  {output_id}: not a single File/Directory, no dataset (see workflow_outputs.py)")
            continue
        output_class = output_data.get('class', 'File')
        output_path = output_data.get('path')

        if not output_path:
            # Fall back to extracting path from location URI
            location = output_data.get('location', '')
            if location.startswith('file://'):
                output_path = location[len('file://'):]

        if not output_path:
            LOGGER.warning(f"No path found for output '{output_id}', skipping")
            continue

        if not os.path.exists(output_path):
            LOGGER.warning(f"Output path does not exist: {output_path}")
            continue

        is_directory = output_class == 'Directory'

        LOGGER.info(f"  {output_id}: {output_path} ({output_class})")
        output_paths[output_id] = {
            'path': output_path,
            'type': output_class,
            'is_directory': is_directory
        }

    # Build file map from all listings (recursively)
    file_map = {}
    for output_data in summary.values():
        # a File[] output is a list of File objects
        for entry in output_data if isinstance(output_data, list) else [output_data]:
            if not isinstance(entry, dict):
                continue
            if entry.get('class') == 'File' and entry.get('path'):
                file_map[entry['basename']] = entry['path']
            file_map.update(_collect_files_from_listing(entry.get('listing', [])))

    LOGGER.info(f"Parsed {len(output_paths)} output(s) from cwltool summary")
    LOGGER.info(f"Built file map with {len(file_map)} files from cwltool summary")
    return output_paths, file_map


def is_stac_catalog(directory_path: str) -> bool:
    """
    Check if a directory contains a STAC catalog
    
    Args:
        directory_path: Path to directory to check
        
    Returns:
        True if directory appears to be a STAC catalog
    """
    if not os.path.isdir(directory_path):
        return False
        
    # Look for catalog.json or collection.json
    catalog_files = ['catalog.json', 'collection.json']
    for catalog_file in catalog_files:
        catalog_path = os.path.join(directory_path, catalog_file)
        if os.path.exists(catalog_path):
            try:
                with open(catalog_path, 'r') as f:
                    data = json.load(f)
                    # Basic STAC validation - check for required fields
                    if 'type' in data and data['type'] in ['Catalog', 'Collection']:
                        return True
            except (json.JSONDecodeError, KeyError):
                continue
                
    return False


def extract_stac_metadata(output_dir: str, file_map: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    """
    Extract comprehensive STAC metadata from an output directory

    Args:
        output_dir: Path to output directory containing catalog.json
        file_map: Optional dict mapping basename to absolute path (from cwltool summary)

    Returns:
        Dictionary with complete STAC catalog metadata or None if not a STAC catalog
    """
    # Find the catalog file
    catalog_file = None
    for filename in ['catalog.json', 'collection.json']:
        potential_path = os.path.join(output_dir, filename)
        if os.path.exists(potential_path):
            catalog_file = potential_path
            break

    if not catalog_file:
        return None

    # Validate it's a STAC catalog
    try:
        with open(catalog_file, 'r') as f:
            data = json.load(f)
            if 'type' not in data or data['type'] not in ['Catalog', 'Collection']:
                return None
    except Exception:
        return None

    # Walk the catalog and extract metadata
    catalog_metadata = extract_stac_catalog_metadata(catalog_file, file_map=file_map)
    if not catalog_metadata:
        return None
    catalog_metadata = catalog_metadata['catalog_data']
    return {
        'is_stac': True,
        'catalog_id': catalog_metadata.get('id'),
        'catalog_path': catalog_metadata.get('catalog_path'),
        'stac_version': catalog_metadata.get('stac_version'),
        'stac_object_type': catalog_metadata.get('stac_object_type'),
        'description': catalog_metadata.get('description'),
        'item_count': catalog_metadata.get('item_count', 0),
        'extent': catalog_metadata.get('extent'),
        'keywords': catalog_metadata.get('keywords', []),
        'license': catalog_metadata.get('license', ''),
        'items': catalog_metadata.get('items', [])
    }


def stage_out_outputs(cwl_file_path: str, base_output_dir: str = "output", summary_file: Optional[str] = None) -> Dict[str, Any]:
    """
    Main stage-out function that discovers and processes CWL outputs

    Args:
        cwl_file_path: Path to the CWL file
        base_output_dir: Base output directory name (fallback)
        summary_file: Path to cwltool --write-summary JSON (optional, preferred over CWL parsing)

    Returns:
        Dictionary with:
        - 'outputs': List of output info dicts (each with output_id, output_dir, stac_metadata if applicable)
        - 'primary_output': The first output directory (for backward compatibility)
    """
    LOGGER.info("=== Stage Out Process ===")
    LOGGER.info(f"CWL file: {cwl_file_path}")
    LOGGER.info(f"Fallback output dir: {base_output_dir}")

    outputs_list = []
    file_map = {}  # Initialize empty file_map for fallback paths

    # Use cwltool summary if available, otherwise fall back to CWL parsing
    if summary_file and os.path.exists(summary_file):
        LOGGER.info(f"Using cwltool summary: {summary_file}")
        output_paths, file_map = parse_cwl_summary(summary_file)
    else:
        if summary_file:
            LOGGER.warning(f"Summary file not found: {summary_file}, falling back to CWL parsing")

        # Parse CWL outputs
        cwl_outputs = parse_cwl_outputs(cwl_file_path)

        if not cwl_outputs:
            LOGGER.warning("No CWL outputs found, falling back to default behavior")
            if os.path.exists(base_output_dir):
                return {
                    'outputs': [],
                    'primary_output': base_output_dir
                }
            return {
                'outputs': [],
                'primary_output': None
            }

        # Resolve actual output paths
        output_paths = resolve_output_paths(cwl_outputs)
        # file_map stays empty dict for fallback path

    if not output_paths:
        LOGGER.warning("No output files found, falling back to default behavior")
        if os.path.exists(base_output_dir):
            return {
                'outputs': [],
                'primary_output': base_output_dir
            }
        return {
            'outputs': [],
            'primary_output': None
        }

    # Process each output
    LOGGER.info("=== Stage Out Summary ===")
    LOGGER.info(f"Total outputs discovered: {len(output_paths)}")

    for output_id, output_info in output_paths.items():
        output_dir = output_info['path']
        is_directory = output_info['is_directory']

        LOGGER.info(f"  {output_id}: {output_dir} ({output_info['type']})")
        output_dict = {
            'output_id': output_id,
            'output_dir': output_dir,
            'output_type': output_info['type'],
            'is_directory': is_directory
        }
        # Extract STAC metadata if this is a directory that's a STAC catalog
        if is_directory:
            stac_metadata = extract_stac_metadata(output_dir, file_map=file_map)
            if stac_metadata:
                output_dict['stac_metadata'] = stac_metadata
                LOGGER.info(f"    STAC: {stac_metadata['stac_object_type']} - {stac_metadata['description']}")
                LOGGER.info(f"    Items: {stac_metadata['item_count']}")

        outputs_list.append(output_dict)

    # Get the primary output (first one)
    first_output = next(iter(output_paths.values()))
    primary_output_path = first_output['path']

    # If it's a file, return its directory
    if not first_output['is_directory']:
        primary_output_path = os.path.dirname(primary_output_path)

    LOGGER.info(f"Primary output directory: {primary_output_path}")

    return {
        'outputs': outputs_list,
        'primary_output': primary_output_path
    }


def main():
    """Command line interface for stage_out"""
    global _JSON_OUTPUT_MODE

    parser = argparse.ArgumentParser(
        description="Stage out CWL outputs and discover actual output paths"
    )
    parser.add_argument(
        "cwl_file",
        help="Path to the CWL file"
    )
    parser.add_argument(
        "--base-output-dir",
        default="output",
        help="Base output directory for fallback (default: output)"
    )
    parser.add_argument(
        "--json-output",
        action="store_true",
        help="Output results as JSON"
    )
    parser.add_argument(
        "--cwl-summary",
        default=None,
        help="Path to cwltool --write-summary JSON output (preferred over CWL parsing)"
    )

    args = parser.parse_args()

    # Set JSON output mode flag early
    _JSON_OUTPUT_MODE = args.json_output

    result = stage_out_outputs(args.cwl_file, args.base_output_dir, summary_file=args.cwl_summary)

    if args.json_output:
        # Output in JSON format for shell script consumption (to stdout only)
        print(json.dumps(result))
    else:
        # Human-readable output
        if result['primary_output']:
            print(f"\nPrimary output directory: {result['primary_output']}")
        else:
            print("\nNo outputs found")
            sys.exit(1)


if __name__ == "__main__":
    main()

# Sample: python stage_out.py '/Users/wphyo/Projects/unity/maap-cwltool-executor/example_workflow.cwl'

# dataset_publish.py

# https://hysds-core.atlassian.net/wiki/spaces/HYS/pages/199853166/Hello+Dataset-+Installation-+Github