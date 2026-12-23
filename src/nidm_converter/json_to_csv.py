#!/usr/bin/env python
"""
MRIQC JSON to CSV Converter

This module converts MRIQC JSON output files to CSV format suitable for NIDM conversion.
Adapted from /home/yibei/stuff2NIDM/Scripts/mriqc_json2csv.py

Key features:
- Extracts MRIQC quality metrics from JSON
- Removes unwanted metadata fields
- Extracts BIDS information (subject, session, task, run, the acq/rec/ce
  entities, and the image's full BIDS name, which tells apart several images
  of one run whatever entity they differ in)
- Auto-generates software metadata CSV from MRIQC provenance
- Adds required fields for NIDM conversion

Author: Adapted from stuff2NIDM for mriqc-nidm_bidsapp
"""

import json
import logging
import platform
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd


def remove_keys(my_dict: Dict, keys_to_remove: List[str]) -> Dict:
    """
    Create a new dictionary without the specified keys.

    This is a pure function that does not modify the input dictionary,
    avoiding side effects and making the behavior more predictable.

    Args:
        my_dict: The dictionary to remove keys from
        keys_to_remove: A list of keys to remove

    Returns:
        A new dictionary with the specified keys removed
    """
    return {key: value for key, value in my_dict.items() if key not in keys_to_remove}


def create_software_metadata_csv(
    json_data: Dict, csv_file_path: Path, logger: logging.Logger
) -> Path:
    """
    Create dynamic software metadata CSV from MRIQC JSON provenance.

    Extracts software information from the MRIQC JSON provenance field
    and generates a software metadata CSV file for NIDM conversion.

    Args:
        json_data: Loaded MRIQC JSON data
        csv_file_path: Path to the output CSV file (used to derive metadata filename)
        logger: Logger instance

    Returns:
        Path to the created software metadata CSV file

    Example output fields:
        - title: 'mriqc'
        - version: '23.1.0'
        - url: 'https://mriqc.readthedocs.io/en/stable/'
        - platform: 'Linux 5.15.0'
        - ID: 'https://scicrunch.org/resolver/RRID:SCR_022942'
    """
    # Extract from provenance if available
    if "provenance" in json_data:
        prov = json_data["provenance"]
        software = prov.get("software", "mriqc")
        version = prov.get("version", "unknown")
    else:
        logger.warning("No provenance field found in JSON, using defaults")
        software = "mriqc"
        version = "unknown"

    # Get system platform info
    platform_info = f"{platform.system()} {platform.release()}"

    # Create software metadata
    software_metadata = {
        "title": software,
        "description": (
            "MRIQC extracts no-reference IQMs (image quality metrics) from "
            "structural (T1w and T2w), functional and diffusion MRI data."
        ),
        "version": version,
        "url": "https://mriqc.readthedocs.io/en/stable/",
        "cmdline": f"{software} --version {version}",  # Simplified cmdline
        "platform": platform_info,
        "ID": "https://scicrunch.org/resolver/RRID:SCR_022942",
    }

    # Write to CSV (use pathlib for robust filename generation)
    df_software = pd.DataFrame(software_metadata, index=[0])
    software_csv_path = csv_file_path.with_name(
        f"{csv_file_path.stem}_software_metadata.csv"
    )
    df_software.to_csv(software_csv_path, index=False)

    logger.info(f"Created software metadata: {software_csv_path}")
    logger.debug(f"  Software: {software} {version}")
    logger.debug(f"  Platform: {platform_info}")

    return software_csv_path


def extract_bids_info(
    json_file_path: Path, json_data: Dict, logger: logging.Logger
) -> Tuple[str, str, str, str]:
    """
    Extract BIDS information from file path and JSON metadata.

    The subject comes from the BIDS metadata in the JSON file if available,
    else from the filename. The session is extract_session_label's; task and
    run are read from the filename.

    Args:
        json_file_path: Path to the MRIQC JSON file
        json_data: Loaded MRIQC JSON data
        logger: Logger instance

    Returns:
        Tuple of (subject_id, session, task, run). The session is "" when
        extract_session_label finds none.

    Examples:
        >>> extract_bids_info(Path('sub-01_ses-01_T1w.json'), {}, logger)
        ('01', '01', 'None', '')

        >>> extract_bids_info(Path('sub-02_task-rest_run-1_bold.json'), {}, logger)
        ('02', '', 'rest', '1')
    """
    # Extract from BIDS metadata if available
    if "bids_meta" in json_data:
        bids_meta = json_data["bids_meta"]
        subj = bids_meta.get("subject", "unknown")
        datatype = bids_meta.get("datatype", "unknown")
        logger.debug(f"Extracted subject from bids_meta: {subj}")
    else:
        # Fallback to filename parsing
        filename = json_file_path.name
        subj = "unknown"

        # Infer datatype from filename for more robust task assignment
        if "_T1w" in filename or "_T2w" in filename:
            datatype = "anat"
        elif "_bold" in filename:
            datatype = "func"
        else:
            datatype = "unknown"

        # Parse BIDS filename pattern for subject
        if filename.startswith("sub-"):
            subj = filename.split("_")[0].replace("sub-", "")
            logger.debug(f"Extracted subject from filename: {subj}")

    filename = json_file_path.name
    ses = extract_session_label(json_file_path)
    task = None
    run = None

    # Look for task in filename (task-XX)
    task_match = re.search(r"task-([^_]+)", filename)
    if task_match:
        task = task_match.group(1)
    else:
        # For anatomical data, task is typically None
        task = "None" if datatype == "anat" else ""

    # Look for run in filename (run-XX)
    run_match = re.search(r"run-([^_]+)", filename)
    if run_match:
        run = run_match.group(1)
    else:
        run = ""

    # A dataset without sessions has no session label. Leave it empty: the
    # NIDM then carries no bids:session_number for the record, as the input
    # NIDM (bidsmri2nidm) carries none for that dataset.
    if ses is None:
        ses = ""
        logger.debug("The image has no session; leaving it empty")

    logger.info(
        f"Extracted BIDS info: subject={subj}, session={ses}, "
        f"task={task}, run={run}"
    )

    return subj, ses, task, run


# BIDS entities that can separate two images sharing subject, session, task
# and run (e.g. sub-X_ses-N_run-1_T1w and sub-X_ses-N_acq-hires_run-1_T1w).
# csv2nidm has no notion of them, so they travel as ordinary annotated
# columns; each one needs a row in mriqc_dictionary_v1.csv or csv2nidm stops
# to ask for an annotation on stdin.
IMAGE_ENTITIES = ("acq", "ce", "rec")


def extract_image_entities(json_file_path: Path) -> Dict[str, str]:
    """
    Extract the acq, ce and rec entities from an MRIQC IQM filename.

    Args:
        json_file_path: Path to the MRIQC JSON file

    Returns:
        Dict mapping each entity in IMAGE_ENTITIES to its label, or "" when
        the filename does not carry it

    Examples:
        >>> extract_image_entities(Path('sub-01_ses-1_acq-hires_run-1_T1w.json'))
        {'acq': 'hires', 'ce': '', 'rec': ''}
    """
    filename = json_file_path.name
    entities = {}
    for entity in IMAGE_ENTITIES:
        match = re.search(rf"(?:^|_){entity}-([^_]+)", filename)
        entities[entity] = match.group(1) if match else ""
    return entities


# Column carrying the full BIDS name of the rated image. Unlike
# IMAGE_ENTITIES it tells apart images that differ in any entity (echo, inv,
# part, dir, ...), so IQM records are matched on it.
BIDS_NAME_COLUMN = "bids_name"


def extract_bids_name(json_file_path: Path) -> str:
    """
    Full BIDS name of the image an MRIQC IQM file rates.

    MRIQC names each IQM JSON after the image it rated, with ".json" in
    place of the image's extension. The filename without ".json" is
    therefore the image's BIDS name: every entity and the suffix, no
    directory and no extension. It is also what bidsmri2nidm's nfo:filename
    for the image reduces to once directory and extension are dropped.

    Args:
        json_file_path: Path to the MRIQC JSON file

    Returns:
        The image's BIDS name

    Examples:
        >>> extract_bids_name(Path('func/sub-01_task-rest_echo-2_bold.json'))
        'sub-01_task-rest_echo-2_bold'
    """
    name = json_file_path.name
    return name[: -len(".json")] if name.endswith(".json") else name


def extract_session_label(json_file_path: Path) -> Optional[str]:
    """
    Session label of an MRIQC IQM file.

    MRIQC keeps the BIDS name of the image it rated, and a BIDS name carries
    ses-<label> whenever the dataset has sessions, so the filename decides.
    A filename without it gets a session only from the image's own BIDS
    directories, sub-<id>/ses-<label>/<anat|func|dwi>/. Any other ses-<label>
    directory is ignored: an output or input path above the MRIQC tree can
    contain one that says nothing about the image.

    Args:
        json_file_path: Path to the MRIQC JSON file

    Returns:
        The session label, or None when the image has no session

    Examples:
        >>> extract_session_label(Path('out/ses-1/sub-01_ses-2_T1w.json'))
        '2'
        >>> extract_session_label(Path('sub-01/ses-3/anat/sub-01_T1w.json'))
        '3'
        >>> extract_session_label(Path('ses-1/sub-01_T1w.json')) is None
        True
    """
    name = json_file_path.name
    match = re.search(r"(?:^|_)ses-([^_]+)", name)
    if match:
        return match.group(1)

    directories = json_file_path.parts[-4:-1]
    if len(directories) == 3:
        subject, session, datatype = directories
        if (
            subject == name.split("_")[0]
            and subject.startswith("sub-")
            and session.startswith("ses-")
            and datatype in ("anat", "func", "dwi")
        ):
            return session[len("ses-"):]
    return None


def convert_mriqc_json_to_csv(
    json_file: Path,
    output_csv: Path,
    logger: Optional[logging.Logger] = None,
) -> Tuple[Path, Path]:
    """
    Convert MRIQC JSON output to CSV format with auto-generated metadata.

    This is the main conversion function that orchestrates the entire
    JSON to CSV transformation process.

    Process:
    1. Load MRIQC JSON file
    2. Extract software metadata from provenance
    3. Remove unwanted fields (bids_meta, provenance, qi_*, size_*, spacing_*)
    4. Extract BIDS information from file path and metadata
    5. Add required NIDM fields (subject_id, ses, task, run, source_url),
       the acq/ce/rec entities and the image's BIDS name, so images of one
       run stay distinct records
    6. Write to CSV file

    Args:
        json_file: Path to MRIQC JSON file
        output_csv: Path for output CSV file
        logger: Logger instance (creates default if not provided)

    Returns:
        Tuple of (csv_path, software_metadata_csv_path)

    Raises:
        FileNotFoundError: If JSON file doesn't exist
        json.JSONDecodeError: If JSON file is malformed
        Exception: For other processing errors

    Example:
        >>> csv_path, metadata_path = convert_mriqc_json_to_csv(
        ...     Path('sub-01_T1w.json'),
        ...     Path('sub-01_mriqc.csv')
        ... )
    """
    # Setup logger if not provided
    if logger is None:
        logger = logging.getLogger(__name__)
        logger.setLevel(logging.INFO)
        if not logger.handlers:
            handler = logging.StreamHandler()
            formatter = logging.Formatter("%(levelname)s: %(message)s")
            handler.setFormatter(formatter)
            logger.addHandler(handler)

    logger.info(f"Converting MRIQC JSON to CSV: {json_file} -> {output_csv}")

    # Read the JSON file
    try:
        with open(json_file, "r") as f:
            data = json.load(f)
        logger.debug(f"Successfully loaded JSON file with {len(data)} fields")
    except FileNotFoundError:
        logger.error(f"JSON file not found: {json_file}")
        raise FileNotFoundError(f"Error: JSON file not found at '{json_file}'")
    except json.JSONDecodeError as e:
        logger.error(f"Invalid JSON format in file: {json_file}")
        raise json.JSONDecodeError(
            f"Error: Invalid JSON format in the file: {e.msg}", e.doc, e.pos
        )

    # Create software metadata CSV BEFORE removing provenance
    software_csv_path = create_software_metadata_csv(data, output_csv, logger)

    # Define keys to remove (unwanted fields)
    keys_to_drop = [
        "bids_meta",
        "provenance",
        "qi_1",
        "qi_2",
        "size_x",
        "size_y",
        "size_z",
        "spacing_x",
        "spacing_y",
        "spacing_z",
    ]

    # Remove unwanted keys (remove_keys is a pure function, no need for .copy())
    updated_data = remove_keys(data, keys_to_drop)
    logger.debug(f"Removed {len(keys_to_drop)} unwanted fields")

    # Extract BIDS information
    subj, ses, task, run = extract_bids_info(json_file, data, logger)
    source_url = str(json_file)  # Use the full path as source URL

    # Add required NIDM fields (ensure subject_id stays as string)
    updated_data.update(
        {
            # Explicitly convert to string to prevent int conversion
            "subject_id": str(subj),
            "ses": str(ses),
            "task": str(task),
            "run": str(run),
            "source_url": source_url,
            **extract_image_entities(json_file),
            BIDS_NAME_COLUMN: extract_bids_name(json_file),
        }
    )

    # Convert to DataFrame and write to CSV
    df = pd.DataFrame(updated_data, index=[0])

    # Ensure BIDS identifier columns are preserved as strings (not converted to int)
    string_columns = [
        "subject_id", "ses", "task", "run", *IMAGE_ENTITIES, BIDS_NAME_COLUMN
    ]
    for col in string_columns:
        if col in df.columns:
            df[col] = df[col].astype(str)

    df.to_csv(output_csv, index=False)

    logger.info(f"Successfully created CSV: {output_csv}")
    logger.info(f"  Fields: {len(df.columns)}")
    logger.info(f"  Rows: {len(df)}")

    return output_csv, software_csv_path


def combine_iqm_csvs(
    csv_paths: List[Path],
    output_csv: Path,
    logger: Optional[logging.Logger] = None,
) -> Path:
    """
    Stack one-row IQM CSVs into a single CSV for one csv2nidm call.

    Anatomical and functional IQMs have different columns; a cell for a
    metric an image does not have is left empty, which csv2nidm skips.
    Values are carried over as text, so identifiers such as "01" or the
    "None" task of anatomical images are not reinterpreted.

    Args:
        csv_paths: CSVs written by convert_mriqc_json_to_csv
        output_csv: Path for the combined CSV
        logger: Optional logger instance

    Returns:
        Path to the combined CSV
    """
    if logger is None:
        logger = logging.getLogger(__name__)

    frames = [
        pd.read_csv(path, dtype=str, keep_default_na=False) for path in csv_paths
    ]
    combined = pd.concat(frames, ignore_index=True, sort=False)
    combined.to_csv(output_csv, index=False)
    logger.info(f"Combined {len(frames)} IQM row(s) into {output_csv}")
    return output_csv


# Command-line interface (for standalone usage)
if __name__ == "__main__":
    import argparse
    import sys

    # Setup logging for CLI
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    logger = logging.getLogger(__name__)

    # Parse command line arguments with argparse for better usability
    parser = argparse.ArgumentParser(
        description="Convert MRIQC JSON output to CSV format for NIDM conversion.",
        epilog="Example: python json_to_csv.py sub-01_T1w.json sub-01_mriqc.csv",
    )
    parser.add_argument(
        "json_file",
        type=Path,
        help="Path to the input MRIQC JSON file",
    )
    parser.add_argument(
        "csv_file",
        type=Path,
        help="Path to the output CSV file",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose (DEBUG level) logging",
    )

    args = parser.parse_args()

    # Adjust logging level if verbose
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    try:
        csv_path, metadata_path = convert_mriqc_json_to_csv(
            args.json_file, args.csv_file, logger
        )
        print("\nSuccess!")
        print(f"  CSV: {csv_path}")
        print(f"  Metadata: {metadata_path}")
    except Exception as e:
        logger.error(f"Conversion failed: {e}")
        sys.exit(1)
