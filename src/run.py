#!/usr/bin/env python3
"""
Main entry point for MRIQC-NIDM BIDSAPP.

This module orchestrates the complete workflow:
1. Detect existing NIDM files (optional)
2. Run MRIQC quality control
3. Convert MRIQC JSON outputs to CSV
4. Convert CSV to NIDM format
5. Support augmentation of existing NIDM files

Follows BIDS Apps specification and patterns from freesurfer_bidsapp.
"""

import argparse
import contextlib
import errno
import glob
import json
import logging
import math
import os
import re
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

from . import __version__
from .mriqc import crashes
from .mriqc.crashes import crashfiles, unratable_anat_inputs
from .mriqc.inputs import exclude_anat_inputs, gate_anat_inputs
from .mriqc.mriqc_runner import MRIQCWrapper, is_dwi_iqm_json, is_iqm_json
from .utils import (
    normalize_label,
    owned_mriqc_option,
    has_empty_modalities_value,
    parse_mriqc_args,
    setup_logging,
    create_dataset_description,
)
from .nidm_converter import (
    NIDMInputNotRetrieved,
    convert_csv_to_nidm,
    convert_mriqc_json_to_csv,
    detect_existing_nidm,
    build_subject_output_path,
    NIDM_FILENAME,
)
from .check_pynidm import pynidm_installation
from .nidm_converter.csv_to_nidm import check_csv2nidm_available
from .nidm_converter.nidm_converter import (
    TEMPORARY_PREFIX,
    dataset_nidm_path,
    session_nidm_candidates,
)
from .nidm_converter.json_to_csv import combine_iqm_csvs, extract_session_label
from .nidm_converter.nidm_merge import (
    check_iqm_records,
    fix_csv2nidm_types,
    merge_iqms_into_nidm,
    restore_bids_labels,
    write_iqm_nidm,
)
from .validators import validate_bids_directory, validate_output_directory
from .nidm_converter.data import get_mriqc_dictionary


# Utility functions are now imported from src.utils
# No duplicate definitions needed here


def _cleanup_nidm_intermediates(subject_dir: Path, logger: logging.Logger) -> None:
    """Remove csv2nidm's scratch files from a directory that is about to be zipped.

    csv2nidm copies the target to "<file>.bak" before each in-place append, and
    its create path writes a "<file>.json" term-mapping sidecar. Neither is part
    of the deliverable.
    """
    for pattern in ("*.ttl.bak", "*.ttl.json"):
        for leftover in subject_dir.glob(pattern):
            try:
                leftover.unlink()
                logger.debug(f"Removed NIDM intermediate: {leftover.name}")
            except OSError as e:
                logger.warning(f"Could not remove {leftover}: {e}")


def _remove_interrupted_temporaries(subject_dir: Path, logger: logging.Logger) -> None:
    """Delete the temporary nidm.ttl a run killed while converting left in
    subject_dir (SIGKILL, a node failure), before this run converts."""
    for leftover in sorted(subject_dir.glob(f"{TEMPORARY_PREFIX}*.ttl")):
        logger.warning(
            f"Removing {leftover.name}, a temporary NIDM file left by an interrupted run"
        )
        leftover.unlink(missing_ok=True)


@contextlib.contextmanager
def _exit_on_sigterm():
    """Raise SystemExit(143) on SIGTERM while active, so finally blocks run;
    Python's default SIGTERM action ends the process without them."""
    def _raise(signum, frame):
        raise SystemExit(128 + signum)

    try:
        previous = signal.signal(signal.SIGTERM, _raise)
    except ValueError:  # not the main thread; leave SIGTERM alone
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _write_iqm_nidm(
    csv_paths: List[Path],
    software_csv_path: Path,
    dictionary_csv: Path,
    staging_dir: Path,
    augmentation_target: Optional[Path],
    subject_ttl_file: Path,
    logger: logging.Logger,
    source_nidm: Optional[Path] = None,
) -> None:
    """Write all IQM rows of a job to subject_ttl_file with one csv2nidm call.

    Calling csv2nidm once per IQM JSON loses data: from the second call on
    it appends (-nidm), and in that mode it skips any row it cannot match to
    an acquisition by session/task/run. That is every row when the target is
    a graph csv2nidm built itself; when the target came from bidsmri2nidm,
    which records run and task only for functional images, T1w rows are
    dropped or linked to a BOLD acquisition. So csv2nidm writes the IQM
    records into a new graph. After fix_csv2nidm_types, that graph is either
    used as the subject's nidm.ttl or attached to the input NIDM with each
    record linked to its own image.

    augmentation_target is the graph the IQM records are attached to, read
    and never written; subject_ttl_file is where the result is written.
    source_nidm is the input NIDM as found in the NIDM input directory, named
    in errors, since that is the file to fix.

    Raises:
        RuntimeError: If csv2nidm fails
        IQMLinkError: If an IQM record cannot be linked to the input NIDM
        IQMLabelError: If csv2nidm's records and the CSV rows do not correspond
    """
    iqm_csv = combine_iqm_csvs(csv_paths, staging_dir / "mriqc_iqms.csv", logger)
    iqm_ttl = staging_dir / "mriqc_iqms.ttl"
    if not convert_csv_to_nidm(
        csv_file=iqm_csv,
        dictionary_csv=dictionary_csv,
        software_metadata_csv=software_csv_path,
        output_ttl=iqm_ttl,
        existing_nidm=None,
        logger=logger,
    ):
        raise RuntimeError(f"Failed to convert {iqm_csv.name} to NIDM")
    # Before either branch, so the output carries the fixes with or without an
    # input NIDM.
    fix_csv2nidm_types(iqm_ttl)
    restore_bids_labels(iqm_ttl, iqm_csv)

    if augmentation_target:
        merge_iqms_into_nidm(
            augmentation_target, iqm_ttl, subject_ttl_file, logger,
            source=source_nidm,
        )
    else:
        write_iqm_nidm(iqm_ttl, subject_ttl_file)


def _voxel_limit(value: str) -> float:
    """argparse type for --max-voxel-size: a positive, finite number of mm."""
    limit = float(value)
    if not math.isfinite(limit) or limit <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive number of mm, got {value}")
    return limit


def _has_no_entries(path: str) -> bool:
    """True if the directory lists no entries.

    One that cannot be listed counts as not empty: the NIDM lookup joins
    fixed names onto the NIDM input directory and lists only sub-<id>/ below
    it, so the directory itself needs only search permission.
    """
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except PermissionError:
        return False


# Path arguments other than --nidm-input-dir, as (attribute, name in errors).
_PATH_ARGUMENTS = (
    ("bids_dir", "bids_dir"),
    ("output_dir", "output_dir"),
    ("mriqc_output_dir", "--mriqc-output-dir"),
)

# What to check when a path named on the command line is not there.
_IN_CONTAINER_HINT = "when running in a container, check that it is mounted"


def _nidm_input_dir(value: str) -> Path:
    """Check an explicit --nidm-input-dir: a directory the lookup can use.

    A directory named on the command line that is not there is a typo, an
    unset variable or a missing bind mount. Without this check every subject
    gets a nidm.ttl without the input document and the job exits 0. The
    default location, <bids_dir>/../NIDM, is not checked and may be absent.

    Raises:
        argparse.ArgumentTypeError: with the reason the directory is unusable.
    """
    # "" is an unset variable in a wrapper; as a path it is the working
    # directory, which can hold a previous run's output.
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    try:
        os.stat(value)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR):
            # With a trailing slash, lstat() follows a link, and stat() fails
            # with ENOTDIR on a file that is there: look at the name itself.
            bare = value.rstrip(os.sep)
            if os.path.exists(bare):
                raise argparse.ArgumentTypeError(f"{value!r} is not a directory")
            if os.path.islink(bare):
                raise argparse.ArgumentTypeError(
                    f"{value!r} is a broken symbolic link (when running in a "
                    "container, check that its target is mounted)"
                )
            raise argparse.ArgumentTypeError(
                f"{value!r} does not exist ({_IN_CONTAINER_HINT})"
            )
        # For example a parent directory without search permission.
        raise argparse.ArgumentTypeError(
            f"{value!r} cannot be accessed: {e.strerror}"
        )
    if not os.path.isdir(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a directory")
    # Without search permission the lookup raises PermissionError mid-run.
    if not os.access(value, os.X_OK):
        raise argparse.ArgumentTypeError(f"{value!r} is not searchable")
    try:
        is_empty = _has_no_entries(value)
    except OSError as e:
        raise argparse.ArgumentTypeError(
            f"{value!r} cannot be accessed: {e.strerror}"
        )
    # No entries at all means no input for any subject: usually a datalad
    # subdataset that was never installed, or an empty mount. Installing the
    # subdataset is not enough for annexed NIDM files: without their content
    # the run fails after MRIQC, so the message names both steps.
    if is_empty:
        raise argparse.ArgumentTypeError(
            f"{value!r} is empty (if it is a datalad subdataset that was never "
            "installed, 'datalad get -n' installs it and 'datalad get' fetches "
            "the NIDM files; when running in a container, check that the right "
            "directory is mounted)"
        )
    return Path(value)


# MRIQC 25's --modalities choices, and its default when none is given.
MRIQC_MODALITIES = ("T1w", "T2w", "bold", "dwi")

# Why dwi IQMs are not converted to NIDM. A column csv2nidm finds no row for
# in the data dictionary makes it ask for an annotation on standard input,
# which fails in a batch job, and no nidm.ttl is written.
DWI_NOT_CONVERTED = (
    "dwi IQMs cannot be converted to NIDM yet (the MRIQC IQM data dictionary "
    "has no dwi metrics)"
)


def _explicit_dwi_request(mriqc_extra_args: List[str]) -> bool:
    """True if the MRIQC command the app builds names dwi in -m.

    Read from parse_mriqc_args, which builds that command: it gives -m,
    --modalities and its prefixes (--mo, --mod, ...) one key, and the last
    of them wins. A bare -m, or none, is not an explicit request: MRIQC then
    runs every modality, and the dwi IQMs are left out of the NIDM
    conversion instead.
    """
    requested = parse_mriqc_args(mriqc_extra_args).get("modalities")
    if requested is True or not requested:
        return False
    if not isinstance(requested, list):
        requested = [requested]
    return "dwi" in requested


def _without_dwi_iqms(
    json_files: List[Path],
    mriqc_dir: Path,
    subject_dir: Path,
    logger: logging.Logger,
) -> List[Path]:
    """The IQM JSONs that are not dwi; the dwi ones are logged in one warning.

    They come from MRIQC run without -m, which rates dwi too, or from a
    --mriqc-output-dir that holds them. They are also listed, relative to
    mriqc_dir, under "dwi_iqms_not_converted" in the subject's
    processing_summary.json, so a nidm.ttl without them is explained in the
    subject's own output and not only in the job log.
    """
    dwi = [f for f in json_files if is_dwi_iqm_json(f)]
    summary_file = subject_dir / "processing_summary.json"
    summary, unreadable = _read_processing_summary(summary_file)
    if dwi:
        logger.warning(
            f"Not converting {len(dwi)} dwi IQM JSON file(s) to NIDM, "
            f"{DWI_NOT_CONVERTED}: " + ", ".join(f.name for f in dwi)
        )
        if summary is None:
            # What it held cannot be kept; say so in the file, so a summary
            # without the gate's keys is not read as the gate finding nothing.
            logger.warning(f"Replacing unreadable {summary_file} ({unreadable})")
            summary = {"earlier_summary_unreadable": unreadable}
        summary["dwi_iqms_not_converted"] = [
            f.relative_to(mriqc_dir).as_posix() for f in dwi
        ]
    elif summary is not None and "dwi_iqms_not_converted" in summary:
        # From an earlier run over other MRIQC output (--skip-mriqc keeps
        # the summary).
        del summary["dwi_iqms_not_converted"]
    else:
        # Nothing to record, or an unreadable summary to leave as it is.
        if summary is None:
            logger.warning(f"Ignoring unreadable {summary_file} ({unreadable})")
        return json_files
    if summary:
        subject_dir.mkdir(parents=True, exist_ok=True)
        summary_file.write_text(json.dumps(summary, indent=2))
    else:
        summary_file.unlink()
    return [f for f in json_files if not is_dwi_iqm_json(f)]


def _read_processing_summary(summary_file: Path) -> Tuple[Optional[dict], str]:
    """The subject's processing_summary.json as a dict, and why it could not
    be read: ({}, "") when there is none, (None, reason) when it cannot be
    read or is not a JSON object, for example a file left empty or cut short
    by a job killed while writing it."""
    if not summary_file.exists():
        return {}, ""
    try:
        summary = json.loads(summary_file.read_text())
    except (OSError, ValueError) as e:
        summary, reason = None, str(e)
    else:
        reason = "not a JSON object"
    if isinstance(summary, dict):
        return summary, ""
    return None, reason


def _mriqc_query(mriqc_kwargs: dict):
    """What MRIQC would select, read out of the arguments it is being given.

    Returns ``(kwargs, requested, user_filters, task_id, run_id)``: the
    arguments with ``--run-id`` taken out, the modalities MRIQC will run, the
    filter file's content keyed by lower-case suffix with ``--run-id`` folded
    in, ``--task-id``, and ``--run-id`` itself.

    A passed-through ``--run-id`` is folded into the filters instead of
    reaching MRIQC: MRIQC sets every requested modality's ``run`` filter from
    it after reading the filter file, which would undo whatever the filter
    file leaves out.
    """
    kwargs = dict(mriqc_kwargs)
    requested = kwargs.get("modalities")
    if requested is True or not requested:
        # No -m, or a bare one: MRIQC runs every modality.
        requested = MRIQC_MODALITIES
    elif isinstance(requested, str):
        requested = [requested]
    user_filters = {}
    if kwargs.get("bids_filter_file"):
        user_filters = {
            key.lower(): value
            for key, value in json.loads(
                Path(kwargs["bids_filter_file"]).read_text()
            ).items()
        }
    run_id = kwargs.pop("run_id", None)
    if run_id is True:
        # A bare --run-id: MRIQC reads it as no run id, so drop it.
        run_id = None
    if run_id is not None:
        runs = run_id if isinstance(run_id, list) else [run_id]
        # As MRIQC's execution.init does: --run-id wins over the file's run.
        for modality in requested:
            user_filters[modality.lower()] = {
                **user_filters.get(modality.lower(), {}), "run": runs
            }

    task_id = kwargs.get("task_id")
    if task_id is True:
        # A bare --task-id: MRIQC reads it as no task id.
        task_id = None
    return kwargs, requested, user_filters, task_id, run_id


def _gate_mriqc_inputs(
    subject_id: str,
    session_id: Optional[str],
    bids_dir: Path,
    max_voxel_size: float,
    mriqc_kwargs: dict,
    filter_file: Path,
    subject_dir: Path,
    logger: logging.Logger,
) -> dict:
    """MRIQC arguments for one subject that leave out anatomicals over the limit.

    Returns a copy of ``mriqc_kwargs`` with a ``bids_filter_file`` and
    ``modalities`` added when an image is too coarse (see
    src/mriqc/inputs.py). Only the modalities MRIQC is asked to run are
    gated, and only among the images a user's filter file already selects; a
    suffix the gate filters gets the user's filter narrowed to the images
    within the limit. Records the skipped images in the subject's
    processing_summary.json.

    A passed-through ``--run-id`` is folded into the filter file instead of
    reaching MRIQC: MRIQC sets every requested modality's ``run`` filter from
    it after reading the filter file, which would undo the gate.

    Raises:
        ValueError: If the images cannot be separated by a BIDS filter, or
            MRIQC would be left with no image to rate.
    """
    kwargs, requested, user_filters, task_id, run_id = _mriqc_query(mriqc_kwargs)

    gate = gate_anat_inputs(
        bids_dir, subject_id, session_id, max_voxel_size,
        modalities=requested, user_filters=user_filters, task=task_id,
    )
    for path, zooms in gate.too_coarse:
        logger.warning(
            f"Not rated by MRIQC, voxels {zooms} mm exceed {max_voxel_size} mm: "
            f"{path.name}"
        )

    summary = {
        "max_voxel_size": max_voxel_size,
        "inputs_too_coarse": {
            path.relative_to(Path(bids_dir).absolute()).as_posix(): list(zooms)
            for path, zooms in gate.too_coarse
        },
        # Rated by MRIQC without a voxel size check: the header was unreadable.
        "inputs_not_checked": [
            path.relative_to(Path(bids_dir).absolute()).as_posix()
            for path in gate.unchecked
        ],
        "modalities_not_run": gate.dropped,
    }
    subject_dir.mkdir(parents=True, exist_ok=True)
    (subject_dir / "processing_summary.json").write_text(json.dumps(summary, indent=2))

    if gate.dropped and not gate.left:
        raise ValueError(
            "nothing left for MRIQC to rate: "
            + ", ".join(path.name for path, _ in gate.too_coarse)
            + f" exceed --max-voxel-size {max_voxel_size} mm, and the other "
            "requested modalities ("
            + (", ".join(m for m in requested if m not in gate.dropped) or "none")
            + ") have no images MRIQC would select"
        )

    if gate.filters or run_id is not None:
        filters = {**user_filters, **gate.filters}
        filter_file.parent.mkdir(parents=True, exist_ok=True)
        filter_file.write_text(json.dumps(filters, indent=2))
        kwargs["bids_filter_file"] = str(filter_file)
        logger.info(f"MRIQC BIDS filter ({filter_file.name}): {json.dumps(filters)}")

    if gate.dropped:
        kwargs["modalities"] = [m for m in requested if m not in gate.dropped]
    return kwargs


def _processing_summary(subject_dir: Path) -> dict:
    """The subject's processing_summary.json, or {} if it cannot be read.

    The same reader the NIDM stage uses, so the two agree on what counts as
    unreadable; here an unreadable file means the merge starts a new one
    rather than losing the retry's own record too.
    """
    summary, _ = _read_processing_summary(subject_dir / "processing_summary.json")
    return summary or {}


def _update_processing_summary(subject_dir: Path, patch: dict) -> None:
    """Merge ``patch`` into the subject's processing_summary.json.

    The gate writes that file before MRIQC runs and the NIDM conversion adds
    to it afterwards, so a containment retry has to merge rather than replace:
    a run with both --max-voxel-size and a contained crash must report both.
    """
    summary = _processing_summary(subject_dir)
    summary.update(patch)
    subject_dir.mkdir(parents=True, exist_ok=True)
    (subject_dir / "processing_summary.json").write_text(json.dumps(summary, indent=2))


def _retry_without_unratable(
    subject_id: str,
    session_id: Optional[str],
    bids_dir: Path,
    mriqc_kwargs: dict,
    new_crashfiles: set,
    mriqc_dir: Path,
    filter_file: Path,
    subject_dir: Path,
    logger: logging.Logger,
) -> Optional[dict]:
    """MRIQC arguments for a second attempt without the image MRIQC crashed on.

    MRIQC 25 fails a whole session when one anatomical image leaves its
    white-matter segmentation empty ("Input inhomogeneity-corrected data seem
    empty"), so the session's other images, the functional runs included, go
    unrated. ``new_crashfiles`` are the crashfiles this attempt added; the
    image each one is about comes from its text (see src/mriqc/crashes.py).

    Returns arguments to run MRIQC again with, or None when there is nothing
    to retry: no crashfile of that kind, none that names an image in this
    dataset, or nothing left for MRIQC to rate once the image is out. The
    caller then lets the subject fail, as it did before.

    Records the excluded images in the subject's processing_summary.json
    whenever a retry is made.
    """
    if not new_crashfiles:
        # Nothing to go on. Either MRIQC failed before any node crashed, or a
        # version of it writes crashfiles somewhere other than this logs/
        # directory, in which case containment has quietly stopped working
        # and only this line will say so.
        logger.warning(
            f"MRIQC left no new crashfile in {mriqc_dir / 'logs'}, so there is "
            f"nothing to say which image it failed on for sub-{subject_id}"
        )
        return None
    unratable = unratable_anat_inputs(new_crashfiles, bids_dir)
    if not unratable:
        return None

    kwargs, requested, user_filters, task_id, run_id = _mriqc_query(mriqc_kwargs)
    try:
        gate = exclude_anat_inputs(
            bids_dir, subject_id, session_id, unratable,
            modalities=requested, user_filters=user_filters, task=task_id,
        )
    except ValueError as e:
        logger.error(
            f"Cannot rerun MRIQC for sub-{subject_id} without "
            + ", ".join(path.name for path in unratable)
            + f": {e}"
        )
        return None
    if gate.dropped and not gate.left:
        logger.error(
            f"Nothing left for MRIQC to rate for sub-{subject_id} without "
            + ", ".join(path.name for path in unratable)
            + "; not rerunning"
        )
        return None
    if not gate.filters and not gate.dropped:
        # The crashfiles named images MRIQC was not selecting anyway (a stale
        # output directory, or an image another filter already excluded), so a
        # rerun would repeat the same failure.
        logger.error(
            f"The images MRIQC crashed on for sub-{subject_id} are not the "
            "ones it was asked to rate; not rerunning"
        )
        return None

    # What was actually left out, which is not every image the crashfiles
    # named: one naming an image MRIQC was not selecting for this subject
    # changes nothing, and the summary must not claim it was excluded.
    excluded = [path for path, _ in gate.too_coarse]
    for path in excluded:
        logger.warning(
            f"MRIQC could not rate {path.name} ({crashes.SEEM_EMPTY}); "
            "rerunning the session without it"
        )

    already = _processing_summary(subject_dir)
    _update_processing_summary(subject_dir, {
        "inputs_mriqc_could_not_rate": sorted(
            path.relative_to(Path(bids_dir).absolute()).as_posix()
            for path in excluded
        ),
        # The voxel-size gate may already have dropped a suffix; this adds the
        # ones left with no ratable image, it does not replace them.
        "modalities_not_run": sorted(
            set(already.get("modalities_not_run", [])) | set(gate.dropped)
        ),
    })

    if gate.filters or run_id is not None:
        filters = {**user_filters, **gate.filters}
        filter_file.parent.mkdir(parents=True, exist_ok=True)
        filter_file.write_text(json.dumps(filters, indent=2))
        kwargs["bids_filter_file"] = str(filter_file)
        logger.info(f"MRIQC BIDS filter ({filter_file.name}): {json.dumps(filters)}")
    if gate.dropped:
        kwargs["modalities"] = [m for m in requested if m not in gate.dropped]
    return kwargs


def _iqm_jsons_of_session(
    json_files: List[Path], session_id: str, logger: logging.Logger
) -> List[Path]:
    """The IQM JSONs whose filename carries ses-<session_id>; the rest are logged.

    A session run writes one session's nidm.ttl, so it may only carry that
    session's IQMs. MRIQC's own output for a session run holds just that
    session, but --mriqc-output-dir can point at a standard MRIQC tree with
    every session of the subject in it.
    """
    in_session, other_sessions = [], []
    for f in json_files:
        same = extract_session_label(f) == session_id
        (in_session if same else other_sessions).append(f)
    if other_sessions:
        logger.info(
            f"Skipping {len(other_sessions)} MRIQC JSON file(s) that are not "
            f"from ses-{session_id}: " + ", ".join(f.name for f in other_sessions)
        )
    return in_session


def _computes_no_iqms(mriqc_kwargs: dict) -> bool:
    """Whether MRIQC is asked for --reports-only or --dry-run.

    MRIQC then runs no workflow, and --reports-only reads the IQM JSONs of an
    earlier run. Its argparse accepts any prefix of an option, so any prefix
    counts; an ambiguous one is a usage error in MRIQC, which computes nothing
    either.
    """
    return any(
        key and option.startswith(key)
        for key in mriqc_kwargs
        for option in ("reports_only", "dry_run")
    )


def _may_be_input_nidm(
    nidm_ttl: Path, nidm_root: Path, subject_id: str, session_id: Optional[str]
) -> bool:
    """Whether nidm_ttl is one of the files the input NIDM lookup tries.

    The NIDM input directory can be the output directory, or link into it; the
    subject's nidm.ttl is then the user's input. Every file the lookup could
    use counts, not only the one it picks, and the paths are compared resolved,
    so this also holds with --skip-nidm-conversion (no lookup is made) and for
    a git-annex link whose content is not here.
    """
    subject_root = nidm_root / f"sub-{subject_id}"
    candidates = [
        *session_nidm_candidates(nidm_root, subject_id, session_id),
        subject_root / NIDM_FILENAME,
        *subject_root.glob("*.ttl"),
        *subject_root.glob("*.jsonld"),
        *subject_root.glob("*.json-ld"),
        dataset_nidm_path(nidm_root),
    ]
    return nidm_ttl.resolve() in {path.resolve() for path in candidates}


def _clear_earlier_outputs(
    subject_id: str,
    session_id: Optional[str],
    subject_dir: Path,
    mriqc_dir: Path,
    nidm_root: Path,
    logger: logging.Logger,
) -> None:
    """Remove what an earlier run left for this subject (and session).

    The NIDM conversion reads every IQM JSON it finds, so those of a run with
    other modalities would be converted as this run's, and would pass for this
    run's when MRIQC writes none. An earlier nidm.ttl would stay beside a run
    that fails. Called just before MRIQC starts, never when it is skipped or
    computes nothing.

    Removed are MRIQC's results directory for the subject or session, its
    HTML reports, and nidm.ttl. MRIQC's logs/, other subjects and sessions,
    and an nidm.ttl that may be this run's input NIDM are left. nidm.ttl goes
    first: if a later removal fails, it does not stay beside partial results.

    Raises:
        ValueError: If a label holds a path separator or a second prefix (the
            paths built from it would not be the subject's own), or an earlier
            result is behind a symbolic link that leads out of subject_dir.
            Nothing is removed in either case.
        OSError: If something cannot be removed.
    """
    for label, prefix in ((subject_id, "sub-"), (session_id, "ses-")):
        if label and ("/" in label or label.startswith(prefix)):
            raise ValueError(f"not a BIDS label: {label!r}")

    results = mriqc_dir / f"sub-{subject_id}"
    prefix = f"sub-{subject_id}"
    if session_id:
        results = results / f"ses-{session_id}"
        prefix += f"_ses-{session_id}"
    earlier = [results, *sorted(mriqc_dir.glob(f"{glob.escape(prefix)}_*.html"))]

    nidm_ttl = subject_dir / NIDM_FILENAME
    if _may_be_input_nidm(nidm_ttl, nidm_root, subject_id, session_id):
        if os.path.lexists(nidm_ttl):
            logger.info(
                f"Leaving {nidm_ttl} in place: the input NIDM lookup can use it"
            )
    else:
        earlier.insert(0, nidm_ttl)

    earlier = [path for path in earlier if os.path.lexists(path)]
    for path in earlier:
        # A link as the last component is removed itself; one above it would
        # lead the removal into a tree that is not this job's alone.
        parent = path.parent.resolve()
        if not parent.is_relative_to(subject_dir.resolve()):
            raise ValueError(
                f"{path} is left by an earlier run and is in {parent}, outside "
                f"{subject_dir}; remove it yourself or use another output directory"
            )
    for path in earlier:
        logger.warning(f"Removing {path}, left by an earlier run")
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def _why_no_input_nidm(
    nidm_root: Path, subject_id: str, session_id: Optional[str]
) -> str:
    """The reason the lookup of detect_existing_nidm found no file in nidm_root.

    A broken symbolic link among the files that lookup tries is not a reason
    here: the lookup raises NIDMInputNotRetrieved for it and the job fails.
    """
    subject_root = nidm_root / f"sub-{subject_id}"
    session_files = session_nidm_candidates(nidm_root, subject_id, session_id)
    if not subject_root.is_dir():
        return f"it has no sub-{subject_id} directory and no nidm.ttl"
    if session_id:
        names = " or ".join(str(p.relative_to(subject_root)) for p in session_files)
        return (
            f"{subject_root} has no {names}, and no NIDM file for the whole "
            "subject"
        )
    if any(subject_root.glob("ses-*/*.ttl")):
        return (
            f"{subject_root} keeps its NIDM per session; pass --session-label "
            "to add the IQMs to one session's NIDM"
        )
    return f"{subject_root} has no NIDM file"


def _log_missing_input_nidm(
    subject_id: str,
    session_id: Optional[str],
    nidm_input_dir: Optional[Path],
    bids_dir: Path,
    logger: logging.Logger,
) -> None:
    """Say that a job writes a standalone nidm.ttl because no input NIDM was found.

    A NIDM directory that exists but has no file for this job is a warning:
    the dataset has NIDM, this subject or session is missing from it, and the
    job still succeeds. Under BABS the job log is the only place this shows.
    With no NIDM directory at all, the run is standalone by choice.
    """
    nidm_root = nidm_input_dir if nidm_input_dir else bids_dir.parent / "NIDM"
    job = f"sub-{subject_id}" + (f" ses-{session_id}" if session_id else "")
    standalone = (
        "writing a standalone nidm.ttl that is not linked to the subject's "
        "other NIDM records"
    )
    if nidm_root.is_dir():
        reason = _why_no_input_nidm(nidm_root, subject_id, session_id)
        logger.warning(
            f"No NIDM input for {job} in {nidm_root}: {reason}; {standalone}"
        )
    elif os.path.lexists(nidm_root):
        logger.warning(
            f"No NIDM input for {job}: {nidm_root} is not a directory (or is a "
            f"broken symbolic link); {standalone}"
        )
    else:
        logger.info(
            f"No NIDM input for {job} ({nidm_root} does not exist): "
            "writing a standalone nidm.ttl"
        )


def find_input_nidm(
    subject_id: str,
    session_id: Optional[str],
    nidm_input_dir: Optional[Path],
    bids_dir: Path,
    logger: logging.Logger,
) -> Optional[Path]:
    """The input NIDM file for the job, or None (detect_existing_nidm's lookup).

    Raises NIDMInputNotRetrieved when the file the lookup would use has no
    content here (a broken symbolic link or an unlocked git-annex pointer
    file).
    """
    return detect_existing_nidm(
        subject_id=subject_id,
        nidm_input_dir=nidm_input_dir,
        bids_dir=bids_dir if not nidm_input_dir else None,
        logger=logger,
        session_id=session_id,
    )


# process_subject's default for input_nidm: look the input NIDM up itself.
LOOK_UP = object()


def process_subject(
    subject_id: str,
    bids_dir: Path,
    output_dir: Path,
    subject_dir: Path,
    mriqc_dir: Path,
    session_id: Optional[str],
    nidm_input_dir: Optional[Path],
    skip_mriqc: bool,
    skip_nidm: bool,
    logger: logging.Logger,
    input_nidm=LOOK_UP,
) -> bool:
    """
    Process a single subject through the MRIQC → NIDM pipeline.

    Args:
        subject_id: Subject identifier (without 'sub-' prefix)
        bids_dir: BIDS dataset directory
        output_dir: Derivative root (used for staging only)
        subject_dir: Per-subject output dir, <output_dir>/sub-<id>[/ses-<x>]
        mriqc_dir: MRIQC output directory (<subject_dir>/mriqc)
        session_id: Session identifier (without 'ses-' prefix), or None
        nidm_input_dir: Optional NIDM input directory
        skip_mriqc: Skip MRIQC execution (use existing output)
        skip_nidm: Skip NIDM conversion
        logger: Logger instance
        input_nidm: The input NIDM file main() already looked up (a Path, or
            None for no input); left out, it is looked up here

    Returns:
        True if successful, False otherwise
    """
    logger.info(f"Processing subject: sub-{subject_id}")

    try:
        # Step 1: Find MRIQC outputs
        # MRIQC keeps its own BIDS-derivative structure inside mriqc_dir, so the
        # IQM JSONs live at <mriqc_dir>/sub-<id>/[ses-<x>/]{anat,func}/*.json.
        subject_mriqc_dir = mriqc_dir / f"sub-{subject_id}"

        if not subject_mriqc_dir.exists():
            logger.warning(
                f"No MRIQC output directory found for sub-{subject_id}: "
                f"{subject_mriqc_dir}"
            )
            return False

        # Find all MRIQC IQM JSON files recursively
        # This handles both session and non-session datasets:
        # - Non-session: sub-01/anat/*.json, sub-01/func/*.json
        # - Session: sub-01/ses-01/anat/*.json, sub-01/ses-01/func/*.json
        # is_iqm_json drops the *_timeseries.json confounds sidecars; the
        # wrapper's output finder uses the same predicate.
        # Sort for deterministic processing order
        json_files = sorted(
            f for f in subject_mriqc_dir.rglob("*.json") if is_iqm_json(f)
        )

        if not json_files:
            logger.warning(f"No MRIQC JSON files found for sub-{subject_id}")
            return False

        if session_id is not None:
            json_files = _iqm_jsons_of_session(json_files, session_id, logger)
            if not json_files:
                logger.error(
                    f"No MRIQC JSON files for sub-{subject_id} ses-{session_id} "
                    f"in {subject_mriqc_dir}"
                )
                return False

        logger.info(f"Found {len(json_files)} MRIQC JSON file(s) for sub-{subject_id}")

        if skip_nidm:
            logger.info("Skipping NIDM conversion (--skip-nidm-conversion flag)")
            return True

        # dwi IQMs never reach csv2nidm (see DWI_NOT_CONVERTED).
        json_files = _without_dwi_iqms(json_files, mriqc_dir, subject_dir, logger)
        if not json_files:
            logger.error(
                f"No NIDM written for sub-{subject_id}: its only MRIQC JSON "
                f"files are dwi, and {DWI_NOT_CONVERTED}"
            )
            return False

        # Step 2: The existing NIDM input. main() looks it up before MRIQC
        # runs and passes the result; a caller that does not is served here,
        # only after the --skip-nidm return: a run that writes no NIDM does
        # not read the input either, so an unfetched input must not fail it.
        if input_nidm is LOOK_UP:
            try:
                existing_nidm = find_input_nidm(
                    subject_id, session_id, nidm_input_dir, bids_dir, logger
                )
            except NIDMInputNotRetrieved as e:
                logger.error(f"sub-{subject_id}: {e}")
                return False
        else:
            existing_nidm = input_nidm

        # Step 3: Process each MRIQC JSON file.
        # The session is decided by the caller (--session-label), not sniffed from
        # filenames -- it determines the output directory, so it has to be known
        # before MRIQC runs, not after.
        # If the caller did not pin a session, warn when MRIQC produced more than
        # one: everything then lands in a single subject-level nidm.ttl. BABS
        # session-level runs always pass --session-label, so this is the
        # subject-level path only.
        if session_id is None:
            found_sessions = {
                m.group(1)
                for m in (re.search(r"_ses-([a-zA-Z0-9]+)", f.name) for f in json_files)
                if m
            }
            if len(found_sessions) > 1:
                logger.warning(
                    f"sub-{subject_id} has multiple sessions "
                    f"({', '.join(sorted(found_sessions))}) but no --session-label was "
                    "given; all sessions will be merged into one "
                    "subject-level nidm.ttl. "
                    "Pass --session-label to write per-session NIDM instead."
                )

        # The README asks for Turtle input NIDM, and the lookup also matches
        # *.jsonld: refuse anything else here, before any conversion, rather
        # than relying on the merge reading another format by its extension.
        if existing_nidm is not None and existing_nidm.suffix != ".ttl":
            logger.error(
                f"Input NIDM {existing_nidm} is not Turtle (.ttl); the app reads "
                "input NIDM as Turtle only. Convert it to Turtle or regenerate "
                "it with bidsmri2nidm."
            )
            return False

        # Logged here, after the checks that end the job before any conversion
        # starts, so a job stopped by them does not announce a standalone
        # nidm.ttl. A conversion that fails later can still leave none.
        if existing_nidm is None:
            _log_missing_input_nidm(
                subject_id, session_id, nidm_input_dir, bids_dir, logger
            )

        # NIDM output sits directly in the subject directory, beside the analysis
        # results, and is ALWAYS named nidm.ttl -- subject identity is carried by
        # the directory, not the filename.
        subject_dir.mkdir(parents=True, exist_ok=True)
        _remove_interrupted_temporaries(subject_dir, logger)
        subject_ttl_file = subject_dir / NIDM_FILENAME
        logger.debug(f"Target NIDM file: {subject_ttl_file}")

        # Intermediates (per-scan CSVs, csv2nidm .bak/.json sidecars) must not end
        # up inside subject_dir -- that directory is what BABS zips and ships.
        # Stage them in a dot-prefixed sibling at the derivative root instead.
        staging_dir = output_dir / ".nidm_work" / f"sub-{subject_id}"
        if session_id:
            staging_dir = staging_dir / f"ses-{session_id}"
        staging_dir.mkdir(parents=True, exist_ok=True)

        # Get data dictionary path
        dictionary_csv = get_mriqc_dictionary()

        # Step 3a: The input NIDM is only read: the merged graph (or, without an
        # input, csv2nidm's own graph) is written to a temporary file beside
        # nidm.ttl and renamed to nidm.ttl once its records check out (Step 3d).
        # A failed conversion therefore leaves no nidm.ttl, rather than a copy
        # of the input that looks like a finished output.
        augmentation_target = existing_nidm
        if existing_nidm:
            logger.info(f"Will augment existing NIDM: {existing_nidm}")

        # Step 3b: Convert every IQM JSON to a one-row CSV
        any_scan_failed = False
        converted_jsons = []
        csv_paths = []
        software_csv_path = None
        for idx, json_file in enumerate(json_files):
            logger.info(f"Converting {json_file.name} ({idx + 1}/{len(json_files)})")
            csv_file = staging_dir / f"{json_file.stem}.csv"
            try:
                csv_path, software_csv_path = convert_mriqc_json_to_csv(
                    json_file, csv_file, logger
                )
            except Exception as e:
                logger.error(f"Failed to convert {json_file.name} to CSV: {e}")
                any_scan_failed = True
                continue
            converted_jsons.append(json_file)
            csv_paths.append(csv_path)

        # Step 3c: One csv2nidm call for all IQM rows of this job, attached
        # to the input NIDM when there is one (see _write_iqm_nidm).
        # From the temporary file's creation to its rename into nidm.ttl, it is
        # removed on any exit: a failed conversion, an exception, Ctrl-C, or
        # SIGTERM (a time limit, scancel), which is turned into SystemExit for
        # this stretch so the cleanup runs (subprocess.run then also kills
        # csv2nidm).
        if csv_paths:
            with _exit_on_sigterm():
                pending_ttl = None
                try:
                    fd, tmp_name = tempfile.mkstemp(
                        prefix=TEMPORARY_PREFIX, suffix=".ttl", dir=subject_dir
                    )
                    pending_ttl = Path(tmp_name)
                    os.close(fd)
                    try:
                        _write_iqm_nidm(
                            csv_paths=csv_paths,
                            software_csv_path=software_csv_path,
                            dictionary_csv=dictionary_csv,
                            staging_dir=staging_dir,
                            augmentation_target=augmentation_target,
                            subject_ttl_file=pending_ttl,
                            logger=logger,
                            source_nidm=existing_nidm,
                        )
                    except Exception as e:
                        logger.error(f"Error during NIDM conversion: {e}")
                        return False

                    # Step 3d: Every converted IQM JSON must be exactly one record.
                    problems = check_iqm_records(pending_ttl, converted_jsons)
                    if problems:
                        logger.error(
                            f"The NIDM written for sub-{subject_id} does not hold one "
                            "MRIQC record per IQM JSON: " + "; ".join(problems)
                        )
                        return False
                    # mkstemp makes the file private; give it the mode a new file gets
                    umask = os.umask(0)
                    os.umask(umask)
                    os.chmod(pending_ttl, 0o666 & ~umask)
                    os.replace(pending_ttl, subject_ttl_file)
                finally:
                    if pending_ttl is not None:
                        pending_ttl.unlink(missing_ok=True)
            logger.info(
                f"Wrote {len(converted_jsons)} MRIQC IQM record(s) to "
                f"{subject_ttl_file.name}"
            )

        # csv2nidm writes a "<nidm_file>.bak" backup next to its target on every
        # append, and the create path drops a "<out>.json" sidecar. Both are
        # intermediates; left in place they would ship inside the subject's zip.
        _cleanup_nidm_intermediates(subject_dir, logger)

        # Drop the staging tree; it exists only to keep CSVs out of subject_dir.
        shutil.rmtree(staging_dir, ignore_errors=True)

        # Log final output. Only Step 3c writes nidm.ttl, and it ran only when
        # some IQM JSON was converted; any other nidm.ttl is an earlier run's.
        if csv_paths:
            size = subject_ttl_file.stat().st_size
            logger.info(
                f"Created consolidated NIDM: {subject_ttl_file} ({size:,} bytes)"
            )
        elif subject_ttl_file.exists():
            logger.warning(
                f"No NIDM written for sub-{subject_id}; {subject_ttl_file} from an "
                "earlier run is left as it was"
            )
        else:
            logger.warning(f"No NIDM written for sub-{subject_id}")

        if any_scan_failed:
            logger.warning(
                f"Some scans failed to process for subject: sub-{subject_id}"
            )
            return False

        logger.info(f"Successfully processed subject: sub-{subject_id}")
        return True

    except Exception as e:
        logger.error(f"Error processing subject sub-{subject_id}: {e}", exc_info=True)
        return False


def main():
    """Main entry point for MRIQC-NIDM BIDSAPP."""
    parser = argparse.ArgumentParser(
        description="MRIQC-NIDM BIDS App - Execute MRIQC and convert to NIDM format",
        epilog="""
MRIQC Arguments:
  Other arguments are passed to MRIQC as MRIQC spells them: a name MRIQC
  defines with the other of dash and underscore is respelled (--omp_nthreads
  reaches MRIQC as --omp-nthreads, --fd-thres as --fd_thres), and values are
  not changed. --participant-label and --session-label belong to this app:
  MRIQC's own --participant_label(s) and --session-id are refused.
  Common MRIQC options include:
    --mem          Maximum memory available (e.g., '16G')
    --nprocs       Maximum number of parallel processes
    --omp-nthreads Maximum number of threads per process
    --no-sub       Disable anonymized metrics submission (default behavior)
    --fd_thres     Framewise displacement threshold
    -m/--modalities  Modalities to rate (T1w T2w bold dwi; default: all).
                   When the app runs MRIQC, dwi needs
                   --skip-nidm-conversion: dwi IQMs cannot be converted
                   to NIDM yet.

  For full MRIQC options, see: https://mriqc.readthedocs.io/
""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Required positional arguments (BIDS Apps standard). The path arguments
    # are parsed as text and made Paths after parsing (_PATH_ARGUMENTS): Path
    # turns "" into ".", which would hide an empty value.
    parser.add_argument(
        "bids_dir",
        help="Path to BIDS dataset directory",
    )
    parser.add_argument(
        "output_dir",
        help="Path to output directory",
    )
    parser.add_argument(
        "analysis_level",
        choices=["participant"],
        help="Analysis level (currently only 'participant' is supported)",
    )

    # Optional arguments
    parser.add_argument(
        "--participant-label",
        nargs="+",
        help="Subject label(s) to process (without 'sub-' prefix)",
    )
    parser.add_argument(
        "--session-label",
        nargs="+",
        help=(
            'Session label(s) to process (without "ses-" prefix, '
            'e.g., "baseline" "followup")'
        ),
    )
    parser.add_argument(
        "--nidm-input-dir",
        # Checked after parsing (_nidm_input_dir), so that only the value in
        # effect is checked when the option is repeated, and --help and
        # --version work whatever it names.
        help=(
            "Directory containing existing NIDM files for augmentation. "
            "If given, it must exist, be searchable and not be empty. "
            "If not provided, will auto-detect at <BIDS_DIR>/../NIDM/ "
            "(standard convention location), which may be absent."
        ),
    )
    parser.add_argument(
        "--skip-mriqc",
        action="store_true",
        help="Skip MRIQC execution, use existing output",
    )
    parser.add_argument(
        "--mriqc-output-dir",
        help="Use existing MRIQC output directory (implies --skip-mriqc)",
    )
    parser.add_argument(
        "--skip-nidm-conversion",
        action="store_true",
        help=(
            "Run MRIQC only, skip NIDM conversion. When the app runs MRIQC "
            "(no --skip-mriqc or --mriqc-output-dir), required to name dwi "
            "in MRIQC's -m/--modalities: dwi IQMs cannot be converted to "
            "NIDM yet. Without -m, MRIQC rates dwi and the NIDM conversion leaves "
            "its IQMs out with a warning"
        ),
    )
    parser.add_argument(
        "--max-voxel-size",
        type=_voxel_limit,
        default=None,
        help=(
            "Leave T1w/T2w images with any voxel dimension above this many mm "
            "out of MRIQC, so that one image MRIQC cannot rate does not fail "
            "the whole session. Off by default. Voxel size does not itself "
            "make MRIQC fail; use it when a dataset's failing images are its "
            "thick-slice ones (ABIDE II UCLA_Long: 2)"
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"MRIQC-NIDM BIDSAPP v{__version__}",
    )

    # Use parse_known_args to capture MRIQC-specific arguments
    args, mriqc_extra_args = parser.parse_known_args()

    # Usage errors like argparse's own (exit status 2), before anything is
    # created or started.
    owned = owned_mriqc_option(mriqc_extra_args)
    if owned:
        parser.error(
            f"{owned[0]} cannot be passed through to MRIQC: the app owns "
            f"that option. Use {owned[1]} instead."
        )
    for dest, name in _PATH_ARGUMENTS:
        value = getattr(args, dest)
        if value is None:
            continue
        # "" is an unset variable in a job script. As a path it is the working
        # directory: an empty output_dir would put the derivatives there.
        if not value.strip():
            parser.error(f"argument {name}: must not be empty")
        setattr(args, dest, Path(value))
    if args.nidm_input_dir is not None:
        try:
            args.nidm_input_dir = _nidm_input_dir(args.nidm_input_dir)
        except argparse.ArgumentTypeError as e:
            parser.error(f"argument --nidm-input-dir: {e}")
    # Asking MRIQC for dwi in a run that converts to NIDM would rate the dwi
    # images and then leave every one of their IQMs out of nidm.ttl. -m is
    # only used when the app runs MRIQC.
    runs_mriqc = not (args.skip_mriqc or args.mriqc_output_dir)
    # An empty -m value (-m=, --modalities=) is not a modality. MRIQC rejects
    # it, but the voxel-size gate could replace it before MRIQC sees it.
    if runs_mriqc and has_empty_modalities_value(mriqc_extra_args):
        parser.error("argument -m/--modalities: expected a modality, got an empty value")
    if (
        runs_mriqc
        and not args.skip_nidm_conversion
        and _explicit_dwi_request(mriqc_extra_args)
    ):
        parser.error(
            f"argument -m/--modalities: {DWI_NOT_CONVERTED}. Drop dwi from "
            "--modalities, or pass --skip-nidm-conversion to run MRIQC on dwi "
            "without NIDM conversion"
        )

    # Validate the input before creating anything or starting MRIQC.
    #
    # A bare exists() check is not enough: a directory that exists but has no
    # dataset_description.json is not a BIDS dataset, and MRIQC started against
    # it fails deep inside the container where the cause is buried in MRIQC's
    # traceback. Under BABS that costs a scheduler slot per subject to learn
    # something we can detect here in microseconds.
    if not validate_bids_directory(args.bids_dir):
        return 1

    # Create the output directory through the validator rather than a bare
    # mkdir: it creates with parents=True exactly as before, but turns a
    # read-only parent or an exhausted quota into a reported error instead of
    # an uncaught PermissionError traceback. It also rejects a path that
    # already exists as a file, and one that exists but is not writable --
    # neither of which mkdir(exist_ok=True) would catch.
    if not validate_output_directory(args.output_dir):
        return 1

    # Setup logging
    logger = setup_logging(args.output_dir, args.verbose, __version__)

    # Check for required tools
    if not args.skip_nidm_conversion and not check_csv2nidm_available():
        logger.error(
            "csv2nidm tool not found. Please ensure PyNIDM is installed. "
            "Install with: pip install pynidm"
        )
        return 1
    if not args.skip_nidm_conversion:
        # Once per run: the PyNIDM installed for csv2nidm, and which csv2nidm.
        pynidm_version, pynidm_location = pynidm_installation()
        logger.info(
            f"PyNIDM {pynidm_version} from {pynidm_location}; "
            f"csv2nidm {shutil.which('csv2nidm')}"
        )

    # Session pinning. BABS session-level jobs always pass --session-label; a
    # subject-level job passes none and everything lands under sub-<id>/.
    session_id = None
    if args.session_label:
        if len(args.session_label) > 1:
            logger.error(
                "Only one --session-label may be given: the session determines the "
                f"output directory. Got: {', '.join(args.session_label)}"
            )
            return 1
        session_id = normalize_label(args.session_label[0], "ses-")

    skip_mriqc = args.skip_mriqc or bool(args.mriqc_output_dir)
    if args.mriqc_output_dir:
        logger.info(f"Using existing MRIQC output: {args.mriqc_output_dir}")

    # Get list of subjects to process
    # Normalize labels to strip 'sub-' prefix if present
    # This makes the code robust to both formats:
    #   --participant-label 0051456
    #   --participant-label sub-0051456
    if args.participant_label:
        subjects = [normalize_label(s, "sub-") for s in args.participant_label]
    else:
        subjects = sorted(
            d.name[4:] for d in args.bids_dir.glob("sub-*") if d.is_dir()
        )

    if not subjects:
        logger.error("No subjects found to process")
        return 1

    # Per-subject output layout: <output_dir>/sub-<id>[/ses-<x>]/ holds nidm.ttl
    # and the mriqc/ results. Resolve both up front so the MRIQC run and the NIDM
    # conversion agree on where things live.
    def _dirs_for(subject_id: str):
        subject_dir = build_subject_output_path(args.output_dir, subject_id, session_id)
        mriqc_dir = (
            Path(args.mriqc_output_dir) if args.mriqc_output_dir
            else subject_dir / "mriqc"
        )
        return subject_dir, mriqc_dir

    # Validate MRIQC directories if skipping execution
    if skip_mriqc:
        missing = [s for s in subjects if not _dirs_for(s)[1].exists()]
        if missing:
            logger.error(
                "MRIQC output directory not found for: "
                + ", ".join(f"sub-{s}" for s in missing)
                + ". This is required when --skip-mriqc or --mriqc-output-dir is used."
            )
            return 1

    logger.info(f"Processing {len(subjects)} subject(s): {', '.join(subjects)}")

    # Each subject's input NIDM, looked up once, before MRIQC: a subject whose
    # input is an unfetched git-annex file, or whose lookup fails on the file
    # system (an unreadable directory, a stale mount), fails in seconds
    # rather than after the MRIQC run, and gets no standalone nidm.ttl. The
    # failure is that subject's only; the others run. With
    # --skip-nidm-conversion the input is not read, so it is not looked up.
    input_nidm = {}
    nidm_not_retrieved = set()
    if not args.skip_nidm_conversion:
        for subject_id in subjects:
            try:
                input_nidm[subject_id] = find_input_nidm(
                    subject_id, session_id, args.nidm_input_dir, args.bids_dir,
                    logger,
                )
            except NIDMInputNotRetrieved as e:
                logger.error(f"sub-{subject_id}: {e}")
                nidm_not_retrieved.add(subject_id)
            except OSError as e:
                logger.error(
                    f"sub-{subject_id}: cannot look up its input NIDM: {e}"
                )
                nidm_not_retrieved.add(subject_id)

    # Subjects whose MRIQC run failed; they are not converted to NIDM.
    mriqc_failed = set()

    # Run MRIQC if not skipped
    if not skip_mriqc:
        logger.info("Running MRIQC quality control...")

        # Parse extra MRIQC arguments passed through from command line
        mriqc_kwargs = parse_mriqc_args(mriqc_extra_args)
        if mriqc_kwargs:
            logger.info(f"MRIQC extra arguments: {mriqc_kwargs}")

        try:
            mriqc_wrapper = MRIQCWrapper(
                bids_dir=args.bids_dir,
                output_dir=args.output_dir,
            )

            # Process participants with extra MRIQC args. Each subject's MRIQC
            # run targets that subject's own directory, so nothing MRIQC writes
            # at its output root (dataset_description.json, .bidsignore, logs/,
            # the *_T1w.html reports) can collide across subjects.
            for subject_id in subjects:
                if subject_id in nidm_not_retrieved:
                    continue
                subject_dir, mriqc_dir = _dirs_for(subject_id)
                logger.info(f"Running MRIQC for sub-{subject_id} → {mriqc_dir}")
                filter_name = f"bids_filter_sub-{subject_id}"
                if session_id:
                    filter_name += f"_ses-{session_id}"
                run_kwargs = mriqc_kwargs
                # The gate and the NIDM conversion rewrite it, so a summary
                # from an earlier run with other settings must not survive
                # into this one's zip.
                (subject_dir / "processing_summary.json").unlink(missing_ok=True)
                try:
                    if args.max_voxel_size is not None:
                        run_kwargs = _gate_mriqc_inputs(
                            subject_id=subject_id,
                            session_id=session_id,
                            bids_dir=args.bids_dir,
                            max_voxel_size=args.max_voxel_size,
                            mriqc_kwargs=mriqc_kwargs,
                            # Scratch, outside sub-<id>/, so it is never zipped.
                            filter_file=mriqc_wrapper.work_dir / f"{filter_name}.json",
                            subject_dir=subject_dir,
                            logger=logger,
                        )
                    # Last, so that a job stopped before MRIQC keeps them.
                    if not _computes_no_iqms(mriqc_kwargs):
                        _clear_earlier_outputs(
                            subject_id=subject_id,
                            session_id=session_id,
                            subject_dir=subject_dir,
                            mriqc_dir=mriqc_dir,
                            nidm_root=(
                                args.nidm_input_dir or args.bids_dir.parent / "NIDM"
                            ),
                            logger=logger,
                        )
                except Exception as e:
                    # Fails this subject only, like an MRIQC failure below.
                    logger.error(f"Cannot run MRIQC for sub-{subject_id}: {e}")
                    mriqc_failed.add(subject_id)
                    continue
                # MRIQC does not clear its logs/ directory, so a crashfile an
                # earlier run of the app left there would be read as this
                # run's failure. Only the ones this attempt adds count.
                before = crashfiles(mriqc_dir)
                try:
                    mriqc_ok = mriqc_wrapper.process_participant(
                        subject_id=subject_id,
                        subject_output_dir=mriqc_dir,
                        session_id=session_id,
                        # Always run MRIQC. Skipping on existing JSONs would let
                        # a re-run into a partly written output dir (T1w done,
                        # bold crashed) build NIDM from the stale subset and
                        # exit 0.
                        skip_existing=False,
                        verbose_count=1 if args.verbose else 0,
                        **run_kwargs,
                    )
                except Exception as e:
                    logger.error(f"MRIQC failed for sub-{subject_id}: {e}")
                    mriqc_ok = False
                if not mriqc_ok:
                    # One anatomical MRIQC cannot rate fails the whole
                    # session, functional runs included. Leave that image out
                    # and rate the rest, once: a second failure is reported.
                    try:
                        retry_kwargs = _retry_without_unratable(
                            subject_id=subject_id,
                            session_id=session_id,
                            bids_dir=args.bids_dir,
                            mriqc_kwargs=run_kwargs,
                            new_crashfiles=crashfiles(mriqc_dir) - before,
                            mriqc_dir=mriqc_dir,
                            filter_file=(
                                mriqc_wrapper.work_dir / f"{filter_name}_retry.json"
                            ),
                            subject_dir=subject_dir,
                            logger=logger,
                        )
                    except Exception as e:
                        # This subject has already failed; working out what to
                        # leave out must not take the other subjects with it.
                        logger.error(
                            f"Cannot work out what MRIQC could not rate for "
                            f"sub-{subject_id}: {e}"
                        )
                        retry_kwargs = None
                    if retry_kwargs is not None:
                        # One attempt, one entry in the wrapper's results.
                        mriqc_wrapper.forget_failure(subject_id, session_id)
                        try:
                            mriqc_ok = mriqc_wrapper.process_participant(
                                subject_id=subject_id,
                                subject_output_dir=mriqc_dir,
                                session_id=session_id,
                                skip_existing=False,
                                verbose_count=1 if args.verbose else 0,
                                **retry_kwargs,
                            )
                        except Exception as e:
                            logger.error(
                                f"MRIQC failed again for sub-{subject_id} after "
                                f"leaving out the image it could not rate: {e}"
                            )
                            # process_participant records a failure itself for
                            # the exceptions it catches; one it does not catch
                            # would leave the participant in neither list.
                            mriqc_wrapper.record_failure(subject_id, session_id)
                            mriqc_ok = False
                # False means MRIQC exited non-zero or wrote no IQM JSON. Any
                # JSONs it did write are a partial set (T1w written, bold
                # crashed), so the subject fails instead of getting a NIDM
                # file that silently lacks the rest.
                if not mriqc_ok:
                    mriqc_failed.add(subject_id)

            logger.info("MRIQC execution completed")

        except Exception as e:
            logger.error(f"MRIQC execution failed: {e}", exc_info=True)
            return 1

    # Process each subject through NIDM conversion
    success_count = 0
    for subject_id in subjects:
        if subject_id in nidm_not_retrieved:
            logger.error(
                f"sub-{subject_id} failed: its input NIDM is not available "
                "(see above); MRIQC was not run and no nidm.ttl was written"
            )
            continue
        if subject_id in mriqc_failed:
            logger.error(
                f"No IQMs for sub-{subject_id}: MRIQC was not run, failed or "
                "produced no IQM JSON (see above); not converting its outputs to NIDM"
            )
            continue
        subject_dir, mriqc_dir = _dirs_for(subject_id)
        if process_subject(
            subject_id=subject_id,
            bids_dir=args.bids_dir,
            output_dir=args.output_dir,
            subject_dir=subject_dir,
            mriqc_dir=mriqc_dir,
            session_id=session_id,
            nidm_input_dir=args.nidm_input_dir,
            skip_mriqc=skip_mriqc,
            skip_nidm=args.skip_nidm_conversion,
            logger=logger,
            **(
                {"input_nidm": input_nidm[subject_id]}
                if subject_id in input_nidm else {}
            ),
        ):
            success_count += 1

    # dataset_description.json belongs at the derivative ROOT, beside the sub-*
    # directories -- deliberately outside the per-subject folder BABS zips, so it
    # is written once by whoever assembles the derivative rather than duplicated
    # into (and fought over by) every subject's zip.
    if not args.skip_nidm_conversion:
        create_dataset_description(args.output_dir, version=__version__, logger=logger)

    # Remove the staging root if every subject cleaned up after itself.
    staging_root = args.output_dir / ".nidm_work"
    if staging_root.exists():
        shutil.rmtree(staging_root, ignore_errors=True)

    # Summary
    logger.info(
        f"Processing complete: {success_count}/{len(subjects)} subjects successful"
    )

    if success_count == len(subjects):
        logger.info("All subjects processed successfully")
        return 0
    elif success_count > 0:
        logger.warning("Some subjects failed to process")
        return 1
    else:
        logger.error("All subjects failed to process")
        return 1


if __name__ == "__main__":
    sys.exit(main())
