"""Containing MRIQC's "seem empty" anatomical crash (ReproNim/ants-nidm_bidsapp#41).

MRIQC 25 fails a whole session when one anatomical image leaves its
white-matter segmentation empty, so the session's other images -- the
functional runs included -- go unrated. ``--max-voxel-size`` predicted which
image that would be from its voxel size, which is a proxy for the real cause
and wrong in both directions. These tests cover containing the failure
instead: name the image from MRIQC's own crashfile, rerun the session without
it, and record the exclusion.

The case behind them is the one the crash was reproduced on (ABIDE II
UCLA_Long sub-51243 ses-1, 2026-12-21): a 1 mm T1w and a 1.5 x 1.5 x 4 mm
``acq-hires`` slab in one session, where MRIQC crashes on the slab.
"""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from src.mriqc.crashes import (
    SEEM_EMPTY,
    crashfiles,
    unratable_anat_input,
    unratable_anat_inputs,
)
from src.mriqc.inputs import exclude_anat_inputs
from src.mriqc.mriqc_runner import MRIQCWrapper
from src.run import main

from .test_mriqc_inputs import FINE, SLAB, _anat, _bids, _bold, _mriqc_selects


def crashfile_text(encoded_in_file: str, error: str = SEEM_EMPTY) -> str:
    """A nipype crashfile as MRIQC 25 writes it, abridged.

    ``encoded_in_file`` is the BIDS path with every ``/`` written as ``..``,
    the way nipype names the iterated node's working directory. Copied in
    shape from the real crashfile of the reproduction run; the node inputs
    after the working directory are what make it long, not what makes it
    informative.
    """
    node_dir = (
        "_entities_subject01.session1.suffixT1w.datatypeanat.extension.nii.gz"
        f"_in_file_{encoded_in_file}"
        "_metadata_FileSize0.0006677154451608658.FileSizeUnitsGB.NumberOfVolumes1"
    )
    return f"""Node: mriqc_wf.anatMRIQC.ComputeIQMs.measures
Working directory: /out/.mriqc_work/mriqc_wf/anatMRIQC/ComputeIQMs/{node_dir}/measures

Node inputs:

human = True
in_fwhm = [4.06638, 3.94307, 6.77183]

Traceback:
\tTraceback (most recent call last):
\t  File "/opt/conda/lib/python3.11/site-packages/mriqc/interfaces/anatomical.py", \
line 116, in _run_interface
\t    raise RuntimeError(
\tRuntimeError: {error}. MRIQC failed to process this dataset.
"""


UCLA_ENCODED = "..bids..sub-01..ses-1..anat..sub-01_ses-1_acq-hires_run-1_T1w.nii.gz"


@pytest.fixture
def ucla(tmp_path):
    """One session with a 1 mm T1w, a 4 mm acq-hires slab, and a bold run."""
    bids = _bids(tmp_path / "bids")
    fine = _anat(bids, "sub-01_ses-1_run-1_T1w.nii.gz", FINE)
    slab = _anat(bids, "sub-01_ses-1_acq-hires_run-1_T1w.nii.gz", SLAB)
    _bold(bids)
    return bids, fine, slab


class TestNamingTheImage:
    """The crashfile names the image; the error text does not."""

    def test_the_error_text_alone_does_not_name_the_image(self, ucla):
        # The premise of the whole change, measured on the reproduction run:
        # no line of MRIQC's output carries both the message and the name.
        bids, _, slab = ucla
        message = f"RuntimeError: {SEEM_EMPTY}. MRIQC failed to process this dataset."
        assert slab.name not in message

    def test_the_crashfile_names_the_image(self, ucla, tmp_path):
        bids, _, slab = ucla
        crash = tmp_path / "crash-20261221-022543-yibei-measures.a0-9cd982ca.txt"
        crash.write_text(crashfile_text(UCLA_ENCODED))
        assert unratable_anat_input(crash, bids) == slab

    def test_the_mount_point_mriqc_saw_need_not_be_the_bids_directory(
        self, ucla, tmp_path
    ):
        # The crashfile says /bids/... because that is the container's mount
        # point. Only the sub-<id>/... tail is used.
        bids, _, slab = ucla
        assert "/bids/" not in str(bids)
        crash = tmp_path / "crash-a.txt"
        crash.write_text(crashfile_text(
            "..some..other..mount..sub-01..ses-1..anat.."
            "sub-01_ses-1_acq-hires_run-1_T1w.nii.gz"
        ))
        assert unratable_anat_input(crash, bids) == slab

    def test_a_dataset_without_sessions_is_mapped_too(self, tmp_path):
        bids = _bids(tmp_path / "bids")
        image = bids / "sub-01" / "anat" / "sub-01_T1w.nii.gz"
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(b"")
        crash = tmp_path / "crash-a.txt"
        crash.write_text(crashfile_text("..bids..sub-01..anat..sub-01_T1w.nii.gz"))
        assert unratable_anat_input(crash, bids) == image

    def test_another_failure_names_no_image(self, ucla, tmp_path):
        bids, _, _ = ucla
        crash = tmp_path / "crash-a.txt"
        crash.write_text(crashfile_text(UCLA_ENCODED, error="Something else broke"))
        assert unratable_anat_input(crash, bids) is None

    def test_an_image_that_is_not_in_this_dataset_names_no_image(self, ucla, tmp_path):
        # Never exclude on a guess: a path that does not resolve is no answer.
        bids, _, _ = ucla
        crash = tmp_path / "crash-a.txt"
        crash.write_text(crashfile_text(
            "..bids..sub-99..ses-1..anat..sub-99_ses-1_run-1_T1w.nii.gz"))
        assert unratable_anat_input(crash, bids) is None

    def test_a_crash_that_does_not_name_its_input_names_no_image(self, ucla, tmp_path):
        bids, _, _ = ucla
        crash = tmp_path / "crash-a.txt"
        crash.write_text(
            f"Node: mriqc_wf.anatMRIQC.ComputeIQMs.measures\n\n"
            f"RuntimeError: {SEEM_EMPTY}.\n"
        )
        assert unratable_anat_input(crash, bids) is None

    def test_a_pickled_crashfile_is_not_unpickled(self, ucla, tmp_path):
        bids, _, _ = ucla
        crash = tmp_path / "crash-a.pklz"
        crash.write_bytes(b"\x80\x04\x95 not a text crashfile")
        assert unratable_anat_input(crash, bids) is None

    def test_the_filename_starting_with_sub_does_not_confuse_the_mapping(
        self, ucla, tmp_path
    ):
        # Both the subject directory and the file name start with "sub-", and
        # so can a directory above the dataset: neither the first nor the last
        # such segment is the subject directory.
        bids, fine, _ = ucla
        crash = tmp_path / "crash-a.txt"
        crash.write_text(crashfile_text(
            "..sub-studies..bids..sub-01..ses-1..anat..sub-01_ses-1_run-1_T1w.nii.gz"))
        assert unratable_anat_input(crash, bids) == fine

    def test_several_crashfiles_give_each_image_once(self, ucla, tmp_path):
        bids, fine, slab = ucla
        for i, encoded in enumerate([
            UCLA_ENCODED,
            UCLA_ENCODED,
            "..bids..sub-01..ses-1..anat..sub-01_ses-1_run-1_T1w.nii.gz",
        ]):
            (tmp_path / f"crash-{i}.txt").write_text(crashfile_text(encoded))
        found = unratable_anat_inputs(
            set(tmp_path.glob("crash-*.txt")), bids)
        assert found == sorted([fine, slab])


class TestFindingCrashfiles:
    def test_only_crash_files_under_logs_are_found(self, tmp_path):
        out = tmp_path / "out"
        (out / "sub-01" / "ses-1" / "mriqc" / "logs").mkdir(parents=True)
        wanted = out / "sub-01" / "ses-1" / "mriqc" / "logs" / "crash-a.txt"
        wanted.write_text("x")
        (out / "sub-01" / "ses-1" / "mriqc" / "logs" / "mriqc.log").write_text("x")
        (out / "sub-01" / "crash-elsewhere.txt").write_text("x")
        assert crashfiles(out) == {wanted}

    def test_the_difference_is_what_an_attempt_added(self, tmp_path):
        logs = tmp_path / "logs"
        logs.mkdir()
        (logs / "crash-old.txt").write_text("x")
        before = crashfiles(tmp_path)
        (logs / "crash-new.txt").write_text("x")
        assert crashfiles(tmp_path) - before == {logs / "crash-new.txt"}


class TestExcludingNamedImages:
    def test_the_filter_selects_the_other_image(self, ucla):
        bids, fine, slab = ucla
        gate = exclude_anat_inputs(bids, "01", "1", [slab], modalities=["T1w", "bold"])
        assert gate.dropped == []
        assert [path for path, _ in gate.too_coarse] == [slab]
        assert _mriqc_selects(bids, "01", "1", "T1w", gate.filters["t1w"]) == [fine.name]

    def test_excluding_the_only_t1w_drops_the_suffix_and_keeps_bold(self, tmp_path):
        bids = _bids(tmp_path / "bids")
        slab = _anat(bids, "sub-01_ses-1_acq-hires_run-1_T1w.nii.gz", SLAB)
        _bold(bids)
        gate = exclude_anat_inputs(bids, "01", "1", [slab], modalities=["T1w", "bold"])
        assert gate.dropped == ["T1w"]
        assert gate.filters == {}
        assert gate.left == ["bold"]

    def test_excluding_the_only_image_leaves_nothing_to_rate(self, tmp_path):
        bids = _bids(tmp_path / "bids")
        slab = _anat(bids, "sub-01_ses-1_acq-hires_run-1_T1w.nii.gz", SLAB)
        gate = exclude_anat_inputs(bids, "01", "1", [slab], modalities=["T1w"])
        assert gate.dropped == ["T1w"]
        assert gate.left == []

    def test_an_image_mriqc_was_not_selecting_changes_nothing(self, ucla):
        bids, fine, slab = ucla
        # The user's own filter already keeps the slab out, so excluding it
        # again must leave the arguments alone.
        gate = exclude_anat_inputs(
            bids, "01", "1", [slab], modalities=["T1w"],
            user_filters={"t1w": {"acquisition": [None]}},
        )
        assert gate.filters == {} and gate.dropped == [] and gate.too_coarse == []

    def test_nothing_to_exclude_changes_nothing(self, ucla):
        bids, _, _ = ucla
        gate = exclude_anat_inputs(bids, "01", "1", [], modalities=["T1w", "bold"])
        assert gate.filters == {} and gate.dropped == []
        assert gate.left == ["T1w", "bold"]

    def test_images_no_filter_can_separate_are_an_error(self, tmp_path):
        # Same rule as the voxel-size gate: never let MRIQC rate an image that
        # was supposed to be left out.
        bids = _bids(tmp_path / "bids")
        for name in ("acq-a_run-1", "acq-b_run-2", "acq-a_run-2"):
            _anat(bids, f"sub-01_ses-1_{name}_T1w.nii.gz", FINE)
        drop = bids / "sub-01" / "ses-1" / "anat" / "sub-01_ses-1_acq-a_run-2_T1w.nii.gz"
        with pytest.raises(ValueError, match="acq-a_run-2"):
            exclude_anat_inputs(bids, "01", "1", [drop], modalities=["T1w"])


class TestMainContainsTheCrash:
    """main() reruns the session without the image MRIQC could not rate.

    ``subprocess.run`` stands in for MRIQC and crashes exactly when the
    arguments still select the slab, decided with pybids the way MRIQC
    selects, not by counting calls.
    """

    def _run(self, bids, out, *extra, slab_crashes=True, crash_text=None):
        calls = []

        def fake_mriqc(cmd, **kwargs):
            calls.append(list(cmd))
            mriqc_out = Path(cmd[2])
            filters = {}
            if "--bids-filter-file" in cmd:
                filters = json.loads(
                    Path(cmd[cmd.index("--bids-filter-file") + 1]).read_text())
            selected = _mriqc_selects(
                bids, "01", "1", "T1w", filters.get("t1w", {})
            ) if "T1w" in (cmd[cmd.index("-m") + 1:] if "-m" in cmd else ["T1w"]) else []
            if slab_crashes and "sub-01_ses-1_acq-hires_run-1_T1w.nii.gz" in selected:
                logs = mriqc_out / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                (logs / f"crash-2026-measures.a0-{len(calls)}.txt").write_text(
                    crash_text if crash_text is not None
                    else crashfile_text(UCLA_ENCODED)
                )
                return subprocess.CompletedProcess(cmd, 1, "", f"{SEEM_EMPTY}.")
            anat = mriqc_out / "sub-01" / "ses-1" / "anat"
            anat.mkdir(parents=True, exist_ok=True)
            (anat / "sub-01_ses-1_run-1_T1w.json").write_text('{"cjv": 0.4}')
            return subprocess.CompletedProcess(cmd, 0, "", "")

        argv = ["run.py", str(bids), str(out), "participant",
                "--participant-label", "01", "--session-label", "1",
                "--skip-nidm-conversion", *extra]
        with patch.object(sys, "argv", argv), \
                patch.object(MRIQCWrapper, "_get_mriqc_version",
                             return_value="25.0.0rc0"), \
                patch("src.mriqc.mriqc_runner.subprocess.run",
                      side_effect=fake_mriqc):
            code = main()
        return code, calls

    @staticmethod
    def _filters(cmd):
        return json.loads(
            Path(cmd[cmd.index("--bids-filter-file") + 1]).read_text())

    def test_the_session_is_rerun_without_the_image_and_succeeds(self, ucla, tmp_path):
        bids, fine, slab = ucla
        code, calls = self._run(bids, tmp_path / "out")
        assert code == 0
        assert len(calls) == 2, "one failed attempt, one retry"
        assert "--bids-filter-file" not in calls[0]
        assert _mriqc_selects(
            bids, "01", "1", "T1w", self._filters(calls[1])["t1w"]
        ) == [fine.name]

    def test_the_excluded_image_is_recorded_in_the_processing_summary(
        self, ucla, tmp_path
    ):
        bids, _, slab = ucla
        code, _ = self._run(bids, tmp_path / "out")
        assert code == 0
        summary = json.loads(
            (tmp_path / "out" / "sub-01" / "ses-1"
             / "processing_summary.json").read_text())
        assert summary["inputs_mriqc_could_not_rate"] == [
            slab.relative_to(bids).as_posix()]
        assert summary["modalities_not_run"] == []

    def test_the_voxel_size_gate_and_the_containment_are_both_reported(
        self, tmp_path
    ):
        # The gate excludes one slab on its voxel size; MRIQC then crashes on
        # a second image the gate let through. The summary must show both.
        bids = _bids(tmp_path / "bids")
        _anat(bids, "sub-01_ses-1_run-1_T1w.nii.gz", FINE)
        coarse = _anat(bids, "sub-01_ses-1_acq-coarse_run-1_T1w.nii.gz", SLAB)
        bad = _anat(bids, "sub-01_ses-1_acq-hires_run-1_T1w.nii.gz", FINE)
        _bold(bids)
        code, calls = self._run(bids, tmp_path / "out", "--max-voxel-size", "2")
        assert code == 0
        assert len(calls) == 2
        summary = json.loads(
            (tmp_path / "out" / "sub-01" / "ses-1"
             / "processing_summary.json").read_text())
        assert summary["inputs_too_coarse"] == {
            coarse.relative_to(bids).as_posix(): list(SLAB)}
        assert summary["inputs_mriqc_could_not_rate"] == [
            bad.relative_to(bids).as_posix()]

    def test_the_anatomical_suffix_is_dropped_when_nothing_else_is_rated(
        self, tmp_path
    ):
        bids = _bids(tmp_path / "bids")
        _anat(bids, "sub-01_ses-1_acq-hires_run-1_T1w.nii.gz", SLAB)
        _bold(bids)
        code, calls = self._run(bids, tmp_path / "out")
        assert code == 0
        assert len(calls) == 2
        i = calls[1].index("-m")
        assert "T1w" not in calls[1][i + 1:]
        summary = json.loads(
            (tmp_path / "out" / "sub-01" / "ses-1"
             / "processing_summary.json").read_text())
        assert summary["modalities_not_run"] == ["T1w"]

    def test_a_crashfile_an_earlier_run_left_behind_does_not_cause_a_rerun(
        self, ucla, tmp_path
    ):
        # MRIQC does not clear logs/; a crash recorded by an earlier run of
        # the app says nothing about this one.
        bids, _, _ = ucla
        out = tmp_path / "out"
        logs = out / "sub-01" / "ses-1" / "mriqc" / "logs"
        logs.mkdir(parents=True)
        (logs / "crash-2025-stale.txt").write_text(crashfile_text(UCLA_ENCODED))

        def fail_without_a_crashfile(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, "", "unrelated failure")

        argv = ["run.py", str(bids), str(out), "participant",
                "--participant-label", "01", "--session-label", "1",
                "--skip-nidm-conversion"]
        calls = []
        with patch.object(sys, "argv", argv), \
                patch.object(MRIQCWrapper, "_get_mriqc_version",
                             return_value="25.0.0rc0"), \
                patch("src.mriqc.mriqc_runner.subprocess.run",
                      side_effect=lambda cmd, **kw: (
                          calls.append(list(cmd))
                          or fail_without_a_crashfile(cmd, **kw))):
            code = main()
        assert code == 1
        assert len(calls) == 1, "no retry on a crashfile this run did not write"

    def test_a_failure_that_is_not_this_crash_is_not_retried(self, ucla, tmp_path):
        bids, _, _ = ucla
        code, calls = self._run(
            bids, tmp_path / "out",
            crash_text=crashfile_text(UCLA_ENCODED, error="Something else broke"))
        assert code == 1
        assert len(calls) == 1

    def test_a_crash_naming_an_image_outside_the_dataset_is_not_retried(
        self, ucla, tmp_path
    ):
        bids, _, _ = ucla
        code, calls = self._run(
            bids, tmp_path / "out",
            crash_text=crashfile_text(
                "..bids..sub-99..ses-1..anat..sub-99_ses-1_run-1_T1w.nii.gz"))
        assert code == 1
        assert len(calls) == 1

    def test_the_retry_is_made_once(self, ucla, tmp_path):
        # The retry crashes too (the fake keeps crashing on every image here),
        # and the subject fails rather than looping.
        bids = _bids(tmp_path / "bids2")
        _anat(bids, "sub-01_ses-1_run-1_T1w.nii.gz", FINE)
        _anat(bids, "sub-01_ses-1_acq-hires_run-1_T1w.nii.gz", SLAB)
        _bold(bids)
        calls = []

        def always_crash(cmd, **kwargs):
            calls.append(list(cmd))
            logs = Path(cmd[2]) / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            (logs / f"crash-{len(calls)}.txt").write_text(
                crashfile_text(UCLA_ENCODED))
            return subprocess.CompletedProcess(cmd, 1, "", f"{SEEM_EMPTY}.")

        argv = ["run.py", str(bids), str(tmp_path / "out"), "participant",
                "--participant-label", "01", "--session-label", "1",
                "--skip-nidm-conversion"]
        with patch.object(sys, "argv", argv), \
                patch.object(MRIQCWrapper, "_get_mriqc_version",
                             return_value="25.0.0rc0"), \
                patch("src.mriqc.mriqc_runner.subprocess.run",
                      side_effect=always_crash):
            code = main()
        assert code == 1
        assert len(calls) == 2

    def test_working_out_the_retry_fails_only_its_own_subject(self, tmp_path):
        # Everything else in the subject loop fails one subject and goes on.
        # Deciding what to leave out must do the same, or one unreadable
        # crashfile costs every later subject its MRIQC run.
        bids = _bids(tmp_path / "bids")
        for sub in ("01", "02"):
            _anat(bids, f"sub-{sub}_ses-1_run-1_T1w.nii.gz", FINE, sub=sub)
            _anat(bids, f"sub-{sub}_ses-1_acq-hires_run-1_T1w.nii.gz", SLAB, sub=sub)
            _bold(bids, sub=sub)
        calls = []

        def fake_mriqc(cmd, **kwargs):
            calls.append(list(cmd))
            out = Path(cmd[2])
            if "sub-01" in str(out):
                logs = out / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                (logs / f"crash-{len(calls)}.txt").write_text(
                    crashfile_text(UCLA_ENCODED))
                return subprocess.CompletedProcess(cmd, 1, "", f"{SEEM_EMPTY}.")
            anat = out / "sub-02" / "ses-1" / "anat"
            anat.mkdir(parents=True, exist_ok=True)
            (anat / "sub-02_ses-1_run-1_T1w.json").write_text('{"cjv": 0.4}')
            return subprocess.CompletedProcess(cmd, 0, "", "")

        argv = ["run.py", str(bids), str(tmp_path / "out"), "participant",
                "--participant-label", "01", "02", "--session-label", "1",
                "--skip-nidm-conversion"]
        with patch.object(sys, "argv", argv), \
                patch.object(MRIQCWrapper, "_get_mriqc_version",
                             return_value="25.0.0rc0"), \
                patch("src.run.unratable_anat_inputs",
                      side_effect=OSError("crashfile unreadable")), \
                patch("src.mriqc.mriqc_runner.subprocess.run",
                      side_effect=fake_mriqc):
            code = main()
        # sub-01 still fails, so the run reports a failure; what must not
        # happen is the loop ending there.
        assert code == 1
        assert sum("sub-02" in str(cmd) for cmd in calls) == 1, \
            "sub-02 still got its MRIQC run"
        assert (tmp_path / "out" / "sub-02" / "ses-1" / "mriqc" / "sub-02"
                / "ses-1" / "anat" / "sub-02_ses-1_run-1_T1w.json").is_file()

    def test_a_subject_rated_on_the_retry_is_not_also_counted_as_a_failure(
        self, ucla, tmp_path
    ):
        bids, _, _ = ucla
        wrappers = []
        real_init = MRIQCWrapper.__init__

        def remember(self, *a, **kw):
            real_init(self, *a, **kw)
            wrappers.append(self)

        with patch.object(MRIQCWrapper, "__init__", remember):
            code, _ = self._run(bids, tmp_path / "out")
        assert code == 0
        [wrapper] = wrappers
        assert wrapper.results["failure"] == []
        assert wrapper.results["success"] == ["sub-01_ses-1"]
