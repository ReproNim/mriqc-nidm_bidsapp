"""Naming the anatomical image MRIQC could not rate, from its own crashfile.

MRIQC 25 stops a whole session with "Input inhomogeneity-corrected data seem
empty" when the tissue segmentation of one anatomical image finds no white
matter it is confident about (``Harmonize`` thresholds the white-matter
partial-volume map at 0.9 and erodes it once; with no voxel left the median is
NaN and the image becomes zeros, so ``ComputeIQMs`` raises). Every other image
of that session, functional runs included, then goes unrated.

Containing that failure means rerunning the session without the offending
image, which first means knowing which image it was. The exception text does
not say: on ABIDE II UCLA_Long sub-51243 ses-1 (reproduced 2026-12-21, app
exit 1) no line of the run log carries both the message and the file name.

The nipype crashfile MRIQC writes under its output ``logs/`` directory does.
It is plain text, and its node working directory embeds the input's path with
every ``/`` written as ``..``::

    Node: mriqc_wf.anatMRIQC.ComputeIQMs.measures
    Working directory: /out/.mriqc_work/mriqc_wf/anatMRIQC/ComputeIQMs/
      _entities_subject51243.session1....extension.nii.gz
      _in_file_..bids..sub-51243..ses-1..anat..sub-51243_ses-1_acq-hires_run-1_T1w.nii.gz
      _metadata_FileSize0.00066...GB.NumberOfVolumes1/measures

That path is the one MRIQC saw, so under a container it names the mount point
(``/bids``) and not the host directory. Only the part from the subject
directory down is used, and it has to resolve to a file that is really in the
BIDS dataset before anything is excluded on its strength.
"""

import logging
import re
from pathlib import Path
from typing import List, Optional, Set

logger = logging.getLogger("mriqc-nidm.crashes")

# mriqc/interfaces/anatomical.py raises this when the harmonized image is empty.
SEEM_EMPTY = "Input inhomogeneity-corrected data seem empty"

# The line the node's working directory is on, and within it the node
# directory name for the iterated input: the BIDS path with every "/"
# replaced by "..", between "_in_file_" and "_metadata".
#
# The second pattern is quadratic in the length of an unbroken run of
# non-whitespace text, because it restarts at every "_in_file_.." and scans
# lazily from there: measured on synthetic input, 176 KB of repeated
# "_in_file_.." with no whitespace took 26.6 s, four times longer per
# doubling. Matching inside one line keeps it to a path's length.
_WORKING_DIRECTORY = re.compile(r"^Working directory:[ \t]*(\S+)[ \t]*$", re.M)
_IN_FILE = re.compile(r"_in_file_(\.\.[^/\s]*?\.nii(?:\.gz)?)_metadata")

# Crashfile formats nipype writes. A .pklz is a pickle: reading it would mean
# unpickling a file written by another program, so it is reported, not read.
_TEXT_SUFFIXES = (".txt", ".rst")


def crashfiles(mriqc_output_dir: Path) -> Set[Path]:
    """Every nipype crashfile in ``mriqc_output_dir``'s own ``logs/``.

    Call it before and after an MRIQC run and take the difference: MRIQC does
    not clear ``logs/``, so a crashfile left by an earlier run of the app would
    otherwise be read as this run's failure.

    Only that one directory is read, not the whole tree: it is where MRIQC 25
    writes them (its output root, which the app gives per subject), and
    walking the tree would cost every subject a pass over all the others when
    ``--mriqc-output-dir`` points at a shared one. A version that writes them
    elsewhere therefore yields nothing here, which the caller reports rather
    than passing over in silence.
    """
    return set((Path(mriqc_output_dir) / "logs").glob("crash-*"))


def unratable_anat_input(crashfile: Path, bids_dir: Path) -> Optional[Path]:
    """The BIDS image ``crashfile`` is the "seem empty" crash of, if it can be named.

    Returns None when the crashfile is some other failure, when it cannot be
    read as text, or when the path it names is not a file in ``bids_dir``: the
    caller must then let the subject fail rather than exclude a guess.
    """
    if crashfile.suffix not in _TEXT_SUFFIXES:
        logger.warning(
            f"Not reading {crashfile.name}: only {', '.join(_TEXT_SUFFIXES)} "
            "crashfiles are read, and a .pklz is a pickle"
        )
        return None
    try:
        text = crashfile.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        logger.warning(f"Could not read the crashfile {crashfile.name}: {e}")
        return None
    if SEEM_EMPTY not in text:
        return None
    working_directory = _WORKING_DIRECTORY.search(text)
    match = _IN_FILE.search(working_directory.group(1)) if working_directory else None
    if not match:
        logger.warning(
            f"{crashfile.name} is the \"{SEEM_EMPTY}\" crash but does not name "
            "its input in the form this reads (nipype's _in_file_.. node "
            "directory)"
        )
        return None
    path = _bids_path(match.group(1), bids_dir)
    if path is None:
        logger.warning(
            f"{crashfile.name} names the input {match.group(1)}, which does not "
            f"resolve to a file under {bids_dir}"
        )
    return path


def _bids_path(encoded: str, bids_dir: Path) -> Optional[Path]:
    """``..bids..sub-01..ses-1..anat..x.nii.gz`` as a path inside ``bids_dir``.

    Only the ``sub-<id>/[ses-<id>/]anat/<file>`` tail is used, so the mount
    point MRIQC saw does not have to be the host's BIDS directory. The tail is
    taken from the end: the file name starts with ``sub-`` as well, and so can
    a directory above the dataset, so the first or last ``sub-`` segment would
    both be wrong.
    """
    segments = [segment for segment in encoded.split("..") if segment]
    for length in (3, 4):  # sub/anat/file, or sub/ses/anat/file
        if (
            len(segments) >= length
            and segments[-length].startswith("sub-")
            and segments[-2] == "anat"
        ):
            candidate = Path(bids_dir).absolute() / Path(*segments[-length:])
            return candidate if candidate.is_file() else None
    return None


def unratable_anat_inputs(
    new_crashfiles: Set[Path], bids_dir: Path
) -> List[Path]:
    """The images of ``new_crashfiles`` that MRIQC could not rate, sorted.

    Crashfiles that are a different failure are skipped silently; one that is
    this failure but cannot be mapped to a BIDS file is skipped loudly, by
    ``unratable_anat_input``.
    """
    found = {
        path
        for crashfile in sorted(new_crashfiles)
        for path in [unratable_anat_input(crashfile, bids_dir)]
        if path is not None
    }
    return sorted(found)
