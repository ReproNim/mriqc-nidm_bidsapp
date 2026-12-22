#!/usr/bin/env python3
"""
Unit tests for MRIQC runner module.

These tests verify the MRIQC runner functionality including:
- Initialization and configuration
- Command generation
- Subject processing
- Output discovery
- Result tracking
"""

import json
import logging
import pytest
from unittest.mock import Mock, patch

from src.mriqc.mriqc_runner import MRIQCWrapper
from src.utils import parse_mriqc_args


@pytest.fixture
def test_dirs(tmp_path):
    """Create test directory structure."""
    bids_dir = tmp_path / "bids"
    output_dir = tmp_path / "output"
    work_dir = tmp_path / "work"

    # Create BIDS dataset structure
    bids_dir.mkdir(parents=True)
    (bids_dir / "dataset_description.json").write_text(
        json.dumps({"Name": "Test Dataset", "BIDSVersion": "1.4.0"})
    )

    # Create subject directories
    for sub in ["01", "02"]:
        sub_dir = bids_dir / f"sub-{sub}" / "anat"
        sub_dir.mkdir(parents=True)
        (sub_dir / f"sub-{sub}_T1w.nii.gz").touch()

    return {
        "bids_dir": bids_dir,
        "output_dir": output_dir,
        "work_dir": work_dir,
    }


@pytest.fixture
def mock_mriqc_version():
    """Mock MRIQC version check."""
    with patch("src.mriqc.mriqc_runner.subprocess.run") as mock_run:
        mock_result = Mock()
        mock_result.returncode = 0
        mock_result.stdout = "MRIQC v0.16.1\n"
        mock_run.return_value = mock_result
        yield mock_run


class TestMRIQCWrapperInit:
    """Test MRIQC wrapper initialization."""

    def test_init_creates_directories(self, test_dirs, mock_mriqc_version):
        """Test that initialization creates required directories."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
            work_dir=test_dirs["work_dir"],
        )

        assert wrapper.output_dir.exists()
        assert wrapper.work_dir.exists()
        # mriqc_dir is NOT created eagerly: run.py passes a per-subject
        # subject_output_dir instead, and creating the fallback would leave a
        # stray directory at the derivative root on every run.
        assert not wrapper.mriqc_dir.exists()

    def test_init_sets_paths(self, test_dirs, mock_mriqc_version):
        """Test that initialization sets correct paths."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        assert wrapper.bids_dir == test_dirs["bids_dir"]
        assert wrapper.output_dir == test_dirs["output_dir"]
        # Per-subject layout: no app-name wrapper directory. Both defaults are
        # dot-prefixed so they can never be mistaken for a sub-* directory or be
        # swept into a subject's zip.
        assert wrapper.mriqc_dir == test_dirs["output_dir"] / ".mriqc"
        assert wrapper.work_dir == test_dirs["output_dir"] / ".mriqc_work"

    def test_init_tracks_results(self, test_dirs, mock_mriqc_version):
        """Test that initialization creates results tracking."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        assert "success" in wrapper.results
        assert "failure" in wrapper.results
        assert "skipped" in wrapper.results
        assert isinstance(wrapper.results["success"], list)

    def test_init_checks_mriqc_version(self, test_dirs, mock_mriqc_version):
        """Test that initialization checks MRIQC version."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        assert wrapper.mriqc_version == "0.16.1"
        mock_mriqc_version.assert_called_once()

    def test_init_handles_missing_mriqc(self, test_dirs):
        """Test that initialization raises error if MRIQC not found."""
        with patch(
            "src.mriqc.mriqc_runner.subprocess.run", side_effect=FileNotFoundError
        ):
            with pytest.raises(RuntimeError, match="MRIQC is not installed"):
                MRIQCWrapper(
                    bids_dir=test_dirs["bids_dir"],
                    output_dir=test_dirs["output_dir"],
                )


class TestMRIQCWrapperCommands:
    """Test MRIQC command generation."""

    def test_create_basic_command(self, test_dirs, mock_mriqc_version):
        """Test basic MRIQC command generation."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        cmd = wrapper._create_mriqc_command(output_dir=wrapper.mriqc_dir)

        assert cmd[0] == "mriqc"
        assert str(test_dirs["bids_dir"]) in cmd
        assert str(wrapper.mriqc_dir) in cmd
        assert "participant" in cmd

    def test_create_command_with_subject(self, test_dirs, mock_mriqc_version):
        """Test MRIQC command with subject filter."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        cmd = wrapper._create_mriqc_command(
            output_dir=wrapper.mriqc_dir, subject_id="01"
        )

        assert "--participant-label" in cmd
        assert "01" in cmd

    def test_create_command_with_session(self, test_dirs, mock_mriqc_version):
        """Test MRIQC command with session filter."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        cmd = wrapper._create_mriqc_command(
            output_dir=wrapper.mriqc_dir, subject_id="01", session_id="01"
        )

        assert "--session-id" in cmd
        assert "01" in cmd

    def test_create_command_with_modalities(self, test_dirs, mock_mriqc_version):
        """Test MRIQC command with modality filters."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        cmd = wrapper._create_mriqc_command(
            output_dir=wrapper.mriqc_dir, modalities=["T1w", "bold"]
        )

        # One -m: MRIQC's -m stores a list, so a second -m would replace it.
        i = cmd.index("-m")
        assert cmd[i:i + 3] == ["-m", "T1w", "bold"]
        assert cmd.count("-m") == 1

    def test_create_command_with_a_multi_value_passthrough(
        self, test_dirs, mock_mriqc_version
    ):
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )
        cmd = wrapper._create_mriqc_command(
            output_dir=wrapper.mriqc_dir, task_id=["rest", "movie"])
        i = cmd.index("--task-id")
        assert cmd[i:i + 3] == ["--task-id", "rest", "movie"]

    def test_create_command_with_one_modality_as_a_string(
        self, test_dirs, mock_mriqc_version
    ):
        # A single passed-through value arrives as a string; iterating it
        # would give -m T 1 w.
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )
        cmd = wrapper._create_mriqc_command(output_dir=wrapper.mriqc_dir, modalities="T1w")
        i = cmd.index("-m")
        assert cmd[i:i + 2] == ["-m", "T1w"]
        assert "T" not in cmd

    def test_create_command_with_performance_params(
        self, test_dirs, mock_mriqc_version
    ):
        """Test MRIQC command with performance parameters."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        cmd = wrapper._create_mriqc_command(
            output_dir=wrapper.mriqc_dir, nprocs=4, mem_gb=16
        )

        assert "--nprocs" in cmd
        assert "4" in cmd
        assert "--mem" in cmd
        assert "16" in cmd

    def test_create_command_with_no_sub(self, test_dirs, mock_mriqc_version):
        """Test MRIQC command with --no-sub flag."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        cmd = wrapper._create_mriqc_command(output_dir=wrapper.mriqc_dir, no_sub=True)

        assert "--no-sub" in cmd

    def test_create_command_with_verbose(self, test_dirs, mock_mriqc_version):
        """Test MRIQC command with verbose flags."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        cmd = wrapper._create_mriqc_command(
            output_dir=wrapper.mriqc_dir, verbose_count=2
        )

        assert cmd.count("-v") == 2

    def test_fd_radius_is_not_a_named_option(self, test_dirs, mock_mriqc_version):
        """MRIQC 25 has no --fd_radius; the wrapper must not invent one."""
        import inspect

        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )
        assert "fd_radius" not in inspect.signature(
            wrapper._create_mriqc_command).parameters

        # Typed by the user, it is an ordinary pass-through, spelled as typed.
        cmd = wrapper._create_mriqc_command(
            output_dir=wrapper.mriqc_dir, **parse_mriqc_args(["--fd-radius", "45"])
        )
        assert "--fd_radius" not in cmd
        assert cmd[cmd.index("--fd-radius") + 1] == "45"

    @pytest.mark.parametrize("typed, expected", [
        (["-mT1w"], ["-m", "T1w"]),
        (["-m=T1w"], ["-m", "T1w"]),
        (["-mT1w", "bold"], ["-m", "T1w", "bold"]),
        (["-fmdwi"], ["-m", "dwi"]),
        (["-fm", "T1w"], ["-m", "T1w"]),
        # An inline value that starts with - stays one token with its option.
        (["--notrack=-mdwi"], ["--notrack=-mdwi"]),
        (["--verbose-reports=-mdwi"], ["--verbose-reports=-mdwi"]),
        (["--run-id=-mdwi"], ["--run-id=-mdwi"]),
        (["--modalities=-mdwi"], ["--modalities=-mdwi"]),
        (["--fd_thres", "0.3"], ["--fd_thres", "0.3"]),
        (["--fd_thres=0.3"], ["--fd_thres", "0.3"]),
        # MRIQC defines these with the other of dash and underscore.
        (["--fd-thres", "0.3"], ["--fd_thres", "0.3"]),
        (["--n-procs", "2"], ["--n_procs", "2"]),
        (["--omp-nthreads", "4"], ["--omp-nthreads", "4"]),
        (["--omp_nthreads", "4"], ["--omp-nthreads", "4"]),
        (["--work_dir=/w"], ["--work-dir", "/w"]),
        (["--task_id", "a", "b"], ["--task-id", "a", "b"]),
        (["--verbose_reports"], ["--verbose-reports"]),
        # A name MRIQC 25.0.0rc0 does not define goes as typed.
        (["--some_flag"], ["--some_flag"]),
        (["--some-other"], ["--some-other"]),
    ])
    def test_passthrough_uses_the_spelling_mriqc_defines(
        self, test_dirs, mock_mriqc_version, typed, expected
    ):
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )
        cmd = wrapper._create_mriqc_command(
            output_dir=wrapper.mriqc_dir, **parse_mriqc_args(typed)
        )
        i = cmd.index(expected[0])
        assert cmd[i:i + len(expected)] == expected

    def test_create_command_with_passthrough_kwargs(
        self, test_dirs, mock_mriqc_version
    ):
        """Test MRIQC command with passthrough arguments via kwargs."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Test passthrough args like those from BABS config
        cmd = wrapper._create_mriqc_command(
            output_dir=wrapper.mriqc_dir,
            subject_id="01",
            mem="16G",  # Passthrough via kwargs
            omp_nthreads=8,  # Passthrough via kwargs
            ica=True,  # Boolean flag
        )

        # Check mem is passed through
        assert "--mem" in cmd
        assert "16G" in cmd

        # Check omp-nthreads is passed (underscore converted to hyphen)
        assert "--omp-nthreads" in cmd
        assert "8" in cmd

        # Check boolean flag
        assert "--ica" in cmd

    def test_create_command_mem_via_kwargs_not_duplicate(
        self, test_dirs, mock_mriqc_version
    ):
        """Test that mem via kwargs doesn't duplicate if mem_gb is also set."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # If both mem_gb (explicit param) and mem (kwargs) are set,
        # mem_gb takes precedence and mem should be skipped
        cmd = wrapper._create_mriqc_command(
            output_dir=wrapper.mriqc_dir,
            mem_gb=32,  # Explicit parameter
            mem="16G",  # Via kwargs - should be ignored
        )

        # Count occurrences of --mem
        mem_count = cmd.count("--mem")
        assert mem_count == 1, f"Expected 1 --mem, got {mem_count}"

        # Should use mem_gb value, not mem kwarg
        assert "32" in cmd


class TestMRIQCWrapperProcessing:
    """Test MRIQC processing functionality."""

    def test_process_participant_success(self, test_dirs, mock_mriqc_version):
        """Test successful participant processing."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Create mock output file first (before mocking subprocess)
        output_file = (
            wrapper.mriqc_dir / "sub-01" / "anat" / "sub-01_T1w.json"
        )
        output_file.parent.mkdir(parents=True)
        output_file.write_text("{}")

        # Mock subprocess.run
        with patch("src.mriqc.mriqc_runner.subprocess.run") as mock_run:
            mock_result = Mock()
            mock_result.returncode = 0
            mock_result.stdout = "Success"
            mock_result.stderr = ""
            mock_run.return_value = mock_result

            result = wrapper.process_participant(subject_id="01", skip_existing=False)

            assert result is True
            assert "sub-01" in wrapper.results["success"]

    def test_process_participant_failure(self, test_dirs, mock_mriqc_version):
        """Test failed participant processing."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Mock subprocess failure
        with patch("src.mriqc.mriqc_runner.subprocess.run") as mock_run:
            mock_result = Mock()
            mock_result.returncode = 1
            mock_result.stderr = "Error occurred"
            mock_run.return_value = mock_result

            result = wrapper.process_participant(subject_id="01")

            assert result is False
            assert "sub-01" in wrapper.results["failure"]

    def test_process_participant_skip_existing(self, test_dirs, mock_mriqc_version):
        """Test skipping already processed participant."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Create existing output
        output_file = wrapper.mriqc_dir / "sub-01" / "anat" / "sub-01_T1w.json"
        output_file.parent.mkdir(parents=True)
        output_file.write_text("{}")

        # Mock subprocess (should not be called)
        with patch("src.mriqc.mriqc_runner.subprocess.run") as mock_run:
            result = wrapper.process_participant(subject_id="01", skip_existing=True)

            assert result is True
            assert "sub-01" in wrapper.results["skipped"]
            mock_run.assert_not_called()

    def test_process_all_participants_with_labels(self, test_dirs, mock_mriqc_version):
        """Test processing multiple specified participants."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Create mock output files first
        for sub in ["01", "02"]:
            output_file = (
                wrapper.mriqc_dir / f"sub-{sub}" / "anat" / f"sub-{sub}_T1w.json"
            )
            output_file.parent.mkdir(parents=True)
            output_file.write_text("{}")

        # Mock subprocess
        with patch("src.mriqc.mriqc_runner.subprocess.run") as mock_run:
            mock_result = Mock()
            mock_result.returncode = 0
            mock_result.stdout = "Success"
            mock_result.stderr = ""
            mock_run.return_value = mock_result

            summary = wrapper.process_all_participants(
                participant_labels=["01", "02"],
                skip_existing=False
            )

            assert summary["success"] == 2
            assert summary["total"] == 2

    def test_process_all_participants_discover_subjects(
        self, test_dirs, mock_mriqc_version
    ):
        """Test processing all participants with auto-discovery."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Create mock output files first
        for sub in ["01", "02"]:
            output_file = (
                wrapper.mriqc_dir
                / f"sub-{sub}"
                / "anat"
                / f"sub-{sub}_T1w.json"
            )
            output_file.parent.mkdir(parents=True)
            output_file.write_text("{}")

        # Mock BIDSLayout
        with patch("src.mriqc.mriqc_runner.BIDSLayout") as mock_layout:
            mock_layout_instance = Mock()
            mock_layout_instance.get_subjects.return_value = ["01", "02"]
            mock_layout.return_value = mock_layout_instance

            # Mock subprocess
            with patch("src.mriqc.mriqc_runner.subprocess.run") as mock_run:
                mock_result = Mock()
                mock_result.returncode = 0
                mock_result.stdout = "Success"
                mock_result.stderr = ""
                mock_run.return_value = mock_result

                summary = wrapper.process_all_participants(skip_existing=False)

                assert summary["success"] == 2
                mock_layout.assert_called_once_with(
                    test_dirs["bids_dir"], validate=False
                )


class TestMRIQCWrapperOutputs:
    """Test MRIQC output discovery and management."""

    def test_find_mriqc_outputs_single_file(self, test_dirs, mock_mriqc_version):
        """Test finding single MRIQC output file."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Create mock output
        output_file = wrapper.mriqc_dir / "sub-01" / "anat" / "sub-01_T1w.json"
        output_file.parent.mkdir(parents=True)
        output_file.write_text("{}")

        outputs = wrapper.find_mriqc_outputs(subject_id="01")

        assert len(outputs) == 1
        assert outputs[0] == output_file

    def test_find_mriqc_outputs_multiple_files(self, test_dirs, mock_mriqc_version):
        """Test finding multiple MRIQC output files."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Create mock outputs
        anat_file = wrapper.mriqc_dir / "sub-01" / "anat" / "sub-01_T1w.json"
        func_file = (
            wrapper.mriqc_dir
            / "sub-01"
            / "func"
            / "sub-01_task-rest_bold.json"
        )

        anat_file.parent.mkdir(parents=True)
        func_file.parent.mkdir(parents=True)
        anat_file.write_text("{}")
        func_file.write_text("{}")

        outputs = wrapper.find_mriqc_outputs(subject_id="01")

        assert len(outputs) == 2

    def test_find_mriqc_outputs_with_session(self, test_dirs, mock_mriqc_version):
        """Test finding MRIQC outputs for specific session."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Create mock output with session
        output_file = (
            wrapper.mriqc_dir
            / "sub-01"
            / "ses-01"
            / "anat"
            / "sub-01_ses-01_T1w.json"
        )
        output_file.parent.mkdir(parents=True)
        output_file.write_text("{}")

        outputs = wrapper.find_mriqc_outputs(subject_id="01", session_id="01")

        assert len(outputs) == 1
        assert "ses-01" in str(outputs[0])

    def test_find_mriqc_outputs_with_modality(self, test_dirs, mock_mriqc_version):
        """Test finding MRIQC outputs filtered by modality."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Create mock outputs including a potential false positive
        t1_file = wrapper.mriqc_dir / "sub-01" / "anat" / "sub-01_T1w.json"
        t2_file = wrapper.mriqc_dir / "sub-01" / "anat" / "sub-01_T2w.json"
        # This should NOT match when filtering for T1w (false positive test)
        false_positive = (
            wrapper.mriqc_dir / "sub-01" / "func" / "sub-01_acq-T1w_bold.json"
        )

        t1_file.parent.mkdir(parents=True, exist_ok=True)
        t2_file.parent.mkdir(parents=True, exist_ok=True)
        false_positive.parent.mkdir(parents=True, exist_ok=True)
        t1_file.write_text("{}")
        t2_file.write_text("{}")
        false_positive.write_text("{}")

        outputs = wrapper.find_mriqc_outputs(subject_id="01", modality="T1w")

        # Should only match the actual T1w file, not the bold file with T1w
        # in acquisition
        assert len(outputs) == 1
        assert outputs[0] == t1_file

    def test_find_mriqc_outputs_no_files(self, test_dirs, mock_mriqc_version):
        """Test finding MRIQC outputs when none exist."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        outputs = wrapper.find_mriqc_outputs(subject_id="01")

        assert len(outputs) == 0

    def test_find_mriqc_outputs_subject_centric_layout(
        self, test_dirs, mock_mriqc_version
    ):
        """run.py passes <out>/sub-01/mriqc; MRIQC writes sub-01/anat under it."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        search_dir = test_dirs["output_dir"] / "sub-01" / "mriqc"
        output_file = search_dir / "sub-01" / "anat" / "sub-01_T1w.json"
        output_file.parent.mkdir(parents=True)
        output_file.write_text("{}")

        outputs = wrapper.find_mriqc_outputs(subject_id="01", search_dir=search_dir)

        assert outputs == [output_file]

    def test_find_mriqc_outputs_subject_centric_layout_with_session(
        self, test_dirs, mock_mriqc_version
    ):
        """Session runs nest the same layout under <out>/sub-01/ses-01/mriqc."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        search_dir = test_dirs["output_dir"] / "sub-01" / "ses-01" / "mriqc"
        output_file = (
            search_dir / "sub-01" / "ses-01" / "anat" / "sub-01_ses-01_T1w.json"
        )
        output_file.parent.mkdir(parents=True)
        output_file.write_text("{}")

        outputs = wrapper.find_mriqc_outputs(
            subject_id="01", session_id="01", search_dir=search_dir
        )

        assert outputs == [output_file]

    def test_find_mriqc_outputs_search_dir_path_contains_sub(
        self, test_dirs, mock_mriqc_version
    ):
        """A 'sub-' elsewhere in the path must not stop sub-<id> being appended."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        search_dir = test_dirs["output_dir"] / "sub-study" / "mriqc"
        output_file = search_dir / "sub-01" / "anat" / "sub-01_T1w.json"
        output_file.parent.mkdir(parents=True)
        output_file.write_text("{}")

        outputs = wrapper.find_mriqc_outputs(subject_id="01", search_dir=search_dir)

        assert outputs == [output_file]

    def test_find_mriqc_outputs_multi_session_without_session_id(
        self, test_dirs, mock_mriqc_version
    ):
        """With no --session-label, MRIQC still writes sub-01/ses-*/anat."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        search_dir = test_dirs["output_dir"] / "sub-01" / "mriqc"
        expected = []
        for ses in ("a", "b"):
            f = search_dir / "sub-01" / f"ses-{ses}" / "anat" / f"sub-01_ses-{ses}_T1w.json"
            f.parent.mkdir(parents=True)
            f.write_text("{}")
            expected.append(f)

        outputs = wrapper.find_mriqc_outputs(subject_id="01", search_dir=search_dir)

        assert outputs == expected

    def test_find_mriqc_outputs_ignores_timeseries_sidecars(
        self, test_dirs, mock_mriqc_version
    ):
        """*_timeseries.json are confounds sidecars, not IQMs (as in run.py)."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        search_dir = test_dirs["output_dir"] / "sub-01" / "mriqc"
        func_dir = search_dir / "sub-01" / "func"
        func_dir.mkdir(parents=True)
        iqm = func_dir / "sub-01_task-rest_bold.json"
        iqm.write_text("{}")
        (func_dir / "sub-01_task-rest_timeseries.json").write_text("{}")

        outputs = wrapper.find_mriqc_outputs(subject_id="01", search_dir=search_dir)

        assert outputs == [iqm]


class TestMRIQCWrapperSubjectCentricRun:
    """process_participant with the per-subject output dir that run.py passes."""

    def test_success_is_not_reported_as_failure(self, test_dirs, mock_mriqc_version):
        """MRIQC exiting 0 with its JSONs in place is a success."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )
        subject_output_dir = test_dirs["output_dir"] / "sub-01" / "mriqc"

        def fake_mriqc(*args, **kwargs):
            output_file = subject_output_dir / "sub-01" / "anat" / "sub-01_T1w.json"
            output_file.parent.mkdir(parents=True)
            output_file.write_text("{}")
            return Mock(returncode=0, stdout="Success", stderr="")

        with patch("src.mriqc.mriqc_runner.subprocess.run", side_effect=fake_mriqc):
            result = wrapper.process_participant(
                subject_id="01", subject_output_dir=subject_output_dir
            )

        assert result is True
        assert wrapper.results["success"] == ["sub-01"]
        assert wrapper.results["failure"] == []

    def test_skip_existing_finds_previous_outputs(self, test_dirs, mock_mriqc_version):
        """Outputs from an earlier run are found, so MRIQC is not run again."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )
        subject_output_dir = test_dirs["output_dir"] / "sub-01" / "mriqc"
        output_file = subject_output_dir / "sub-01" / "anat" / "sub-01_T1w.json"
        output_file.parent.mkdir(parents=True)
        output_file.write_text("{}")

        with patch("src.mriqc.mriqc_runner.subprocess.run") as mock_run:
            result = wrapper.process_participant(
                subject_id="01", subject_output_dir=subject_output_dir
            )

        assert result is True
        assert wrapper.results["skipped"] == ["sub-01"]
        mock_run.assert_not_called()

    def test_zero_exit_without_iqm_json_is_an_error_naming_the_path(
        self, test_dirs, mock_mriqc_version, caplog
    ):
        """No IQM JSON after exit 0 fails the subject and says where it looked.

        This is how the #27 finder bug showed up; the message must point at
        the searched directory, not at an MRIQC crash.
        """
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )
        subject_output_dir = test_dirs["output_dir"] / "sub-01" / "mriqc"

        with patch(
            "src.mriqc.mriqc_runner.subprocess.run",
            return_value=Mock(returncode=0, stdout="", stderr=""),
        ), caplog.at_level(logging.ERROR, logger="mriqc-nidm.wrapper"):
            result = wrapper.process_participant(
                subject_id="01", subject_output_dir=subject_output_dir,
                session_id="a",
            )

        assert result is False
        assert wrapper.results["failure"] == ["sub-01_ses-a"]
        searched = str(subject_output_dir / "sub-01" / "ses-a")
        assert any(
            r.levelno == logging.ERROR and searched in r.getMessage()
            for r in caplog.records
        )


class TestMRIQCWrapperSummary:
    """Test result tracking and summary functionality."""

    def test_get_processing_summary(self, test_dirs, mock_mriqc_version):
        """Test getting processing summary."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        wrapper.results["success"] = ["sub-01", "sub-02"]
        wrapper.results["failure"] = ["sub-03"]
        wrapper.results["skipped"] = ["sub-04"]

        summary = wrapper.get_processing_summary()

        assert summary["total"] == 4
        assert summary["success"] == 2
        assert summary["failure"] == 1
        assert summary["skipped"] == 1

    def test_save_processing_summary(self, test_dirs, mock_mriqc_version):
        """Test saving processing summary to file."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        wrapper.results["success"] = ["sub-01"]

        output_path = wrapper.save_processing_summary()

        assert output_path.exists()
        with open(output_path) as f:
            saved_summary = json.load(f)
            assert "timestamp" in saved_summary
            assert "mriqc_version" in saved_summary
            assert saved_summary["success"] == 1

    def test_create_dataset_description(self, test_dirs, mock_mriqc_version):
        """Test creating dataset_description.json."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        desc_path = wrapper.create_dataset_description()

        assert desc_path.exists()
        with open(desc_path) as f:
            desc = json.load(f)
            assert desc["Name"] == "MRIQC - MRI Quality Control"
            assert desc["DatasetType"] == "derivative"
            assert "GeneratedBy" in desc
            assert len(desc["GeneratedBy"]) == 2

    def test_create_dataset_description_skip_existing(
        self, test_dirs, mock_mriqc_version
    ):
        """Test that existing dataset_description.json is not overwritten."""
        wrapper = MRIQCWrapper(
            bids_dir=test_dirs["bids_dir"],
            output_dir=test_dirs["output_dir"],
        )

        # Create existing file
        wrapper.mriqc_dir.mkdir(parents=True, exist_ok=True)
        desc_path = wrapper.mriqc_dir / "dataset_description.json"
        desc_path.write_text('{"Name": "Existing"}')

        # Should not overwrite
        returned_path = wrapper.create_dataset_description()

        assert returned_path == desc_path
        with open(desc_path) as f:
            desc = json.load(f)
            assert desc["Name"] == "Existing"
