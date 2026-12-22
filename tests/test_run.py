#!/usr/bin/env python3
"""
Unit tests for the run module.

These tests verify the CLI argument parsing and passthrough functionality.
"""


import copy
import pickle
import re
from pathlib import Path

import pytest

from src.utils import (
    MRIQC_LONG_OPTIONS,
    MRIQC_OPTIONS_VERSION,
    PassThroughKey,
    mriqc_spelling,
    owned_mriqc_option,
    parse_mriqc_args,
)


class TestParseMriqcArgs:
    """Test MRIQC argument parsing functionality."""

    def test_zero_padded_labels_keep_their_padding(self):
        # task-01 and task-1 are different BIDS entities.
        assert parse_mriqc_args(["--task-id", "01"]) == {"task_id": "01"}
        assert parse_mriqc_args(["--task-id=01"]) == {"task_id": "01"}
        assert parse_mriqc_args(["--task-id", "01", "02", "rest"]) == {
            "task_id": ["01", "02", "rest"]}
        assert parse_mriqc_args(["--run-id", "01", "2"]) == {"run_id": ["01", "2"]}

    def test_parse_key_value_pairs(self):
        """Test parsing key-value argument pairs."""
        args = ["--mem", "16G", "--nprocs", "12", "--omp-nthreads", "8"]
        result = parse_mriqc_args(args)

        assert result == {"mem": "16G", "nprocs": "12", "omp_nthreads": "8"}

    def test_parse_boolean_flags(self):
        """Test parsing boolean flag arguments."""
        args = ["--ica", "--no-sub"]
        result = parse_mriqc_args(args)

        assert result == {"ica": True, "no_sub": True}

    def test_parse_mixed_args(self):
        """Test parsing mixed key-value and boolean arguments."""
        args = ["--mem", "16G", "--ica", "--nprocs", "4"]
        result = parse_mriqc_args(args)

        assert result == {"mem": "16G", "ica": True, "nprocs": "4"}

    def test_parse_multiple_values(self):
        args = ["--modalities", "T1w", "bold", "--nprocs", "4"]
        assert parse_mriqc_args(args) == {"modalities": ["T1w", "bold"], "nprocs": "4"}

    def test_parse_short_modalities_flag(self):
        assert parse_mriqc_args(["-m", "T1w", "bold"]) == {"modalities": ["T1w", "bold"]}

    @pytest.mark.parametrize("typed, expected", [
        (["-mT1w"], "T1w"),
        (["-m=T1w"], "T1w"),
        (["-mT1w", "bold"], ["T1w", "bold"]),
        (["-m=T1w", "bold", "--nprocs", "2"], ["T1w", "bold"]),
        # The last of -m and its attached forms wins, as in MRIQC.
        (["-m", "dwi", "-mT1w"], "T1w"),
        (["-mT1w", "-m", "dwi"], "dwi"),
        # After MRIQC's value-less short flags (-f, -v): -fmdwi is -f -m dwi.
        (["-fmdwi"], "dwi"),
        (["-vfm=T1w"], "T1w"),
        (["-fm", "T1w", "bold"], ["T1w", "bold"]),
        (["-fmT1w", "bold"], ["T1w", "bold"]),
        # An empty value is kept, not dropped, so it can be refused.
        (["-m="], ""),
    ])
    def test_parse_attached_short_modalities(self, typed, expected):
        assert parse_mriqc_args(typed)["modalities"] == expected

    @pytest.mark.parametrize("typed", [
        ["-f"], ["-fv"], ["-fx"], ["-fw", "/w"], ["-x"],
    ])
    def test_other_single_dash_tokens_are_still_skipped(self, typed):
        assert parse_mriqc_args(typed) == {}

    def test_parse_equals_form(self):
        args = ["--bids-filter-file=/x/my_filter.json", "--mem=16G"]
        assert parse_mriqc_args(args) == {
            "bids_filter_file": "/x/my_filter.json", "mem": "16G"}

    def test_parse_empty_args(self):
        """Test parsing empty argument list."""
        args = []
        result = parse_mriqc_args(args)

        assert result == {}

    def test_parse_number_like_value_stays_a_string(self):
        """A value is a string unless MRIQC's option is known to be numeric."""
        args = ["--fd-radius", "45.5"]
        result = parse_mriqc_args(args)

        assert result == {"fd_radius": "45.5"}

    def test_parse_string_value_not_number(self):
        """Test that non-numeric strings are kept as strings."""
        args = ["--mem", "16G", "--work-dir", "/tmp/work"]
        result = parse_mriqc_args(args)

        assert result["mem"] == "16G"
        assert result["work_dir"] == "/tmp/work"

    def test_hyphen_to_underscore_conversion(self):
        """Test that hyphens in arg names are converted to underscores."""
        args = ["--omp-nthreads", "8", "--fd-radius", "50"]
        result = parse_mriqc_args(args)

        assert "omp_nthreads" in result
        assert "fd_radius" in result
        # Verify hyphens are NOT in keys
        assert "omp-nthreads" not in result
        assert "fd-radius" not in result

    def test_parse_consecutive_flags(self):
        """Test parsing multiple consecutive boolean flags."""
        args = ["--ica", "--no-sub", "--dry-run"]
        result = parse_mriqc_args(args)

        assert result == {"ica": True, "no_sub": True, "dry_run": True}

    def test_parse_negative_number(self):
        """Test that negative numbers are handled correctly."""
        # Note: This is an edge case - negative numbers start with '-'
        # but should be treated as values, not flags
        args = ["--threshold", "-0.5"]
        result = parse_mriqc_args(args)

        # Current implementation treats -0.5 as a flag, which is a known limitation
        # This test documents the current behavior
        assert "threshold" in result
        # The -0.5 would be treated as boolean True since it starts with '-'
        assert result["threshold"] is True

    def test_parse_typical_babs_config(self):
        """Test parsing typical BABS config arguments."""
        # These are the exact args from the error log that prompted this feature
        args = ["--mem", "16G", "--nprocs", "12", "--omp-nthreads", "8"]
        result = parse_mriqc_args(args)

        assert result["mem"] == "16G"
        assert result["nprocs"] == "12"
        assert result["omp_nthreads"] == "8"


class TestOwnedOptions:
    """owned_mriqc_option finds the pass-through flags the app owns."""

    @pytest.mark.parametrize("typed, flag, instead", [
        (["--participant_label", "2"], "--participant_label", "--participant-label"),
        (["--participant-label", "2"], "--participant-label", "--participant-label"),
        (["--participant_label=2"], "--participant_label", "--participant-label"),
        # MRIQC's plural aliases: the same option, the last occurrence wins.
        (["--participant-labels", "2"], "--participant-labels", "--participant-label"),
        (["--participant_labels", "2"], "--participant_labels", "--participant-label"),
        (["--participant_labels=2"], "--participant_labels", "--participant-label"),
        # Abbreviations MRIQC's argparse takes.
        (["--participant_lab", "2"], "--participant_lab", "--participant-label"),
        (["--participant-labe", "2"], "--participant-labe", "--participant-label"),
        (["--ica", "--session-id", "2"], "--session-id", "--session-label"),
        (["--session_id=2"], "--session_id", "--session-label"),
        (["--session-i", "2"], "--session-i", "--session-label"),
        # The app's own option with an underscore falls through its parser.
        (["--session_label", "2"], "--session_label", "--session-label"),
    ])
    def test_finds_the_owned_flag_and_its_remedy(self, typed, flag, instead):
        assert owned_mriqc_option(typed) == (flag, instead)

    @pytest.mark.parametrize("typed", [
        [], ["--task-id", "01"], ["--fd_thres", "0.3"], ["-m", "T1w"], ["--"],
        ["--bids-filter-file=participant_label"],
        ["--species", "human"], ["--start-idx", "1"],
    ])
    def test_ignores_everything_else(self, typed):
        assert owned_mriqc_option(typed) is None

    def test_no_other_mriqc_option_is_claimed(self):
        # Every MRIQC option string and every prefix of it, apart from the
        # owned ones (and the prefixes shared with them).
        owned = {"participant-label", "participant-labels", "participant_label",
                 "participant_labels", "session-id"}
        for option in MRIQC_LONG_OPTIONS - owned:
            for n in range(1, len(option) + 1):
                prefix = option[:n]
                got = owned_mriqc_option(["--" + prefix])
                shared = any(o.replace("-", "_").startswith(prefix.replace("-", "_"))
                             for o in owned)
                assert (got is not None) == shared, (prefix, got)


class TestMriqcSpelling:
    def test_mriqc_option_strings_are_kept(self):
        for option in MRIQC_LONG_OPTIONS:
            assert mriqc_spelling(option) == option

    @pytest.mark.parametrize("typed, expected", [
        ("fd-thres", "fd_thres"), ("omp_nthreads", "omp-nthreads"),
        ("n-cpus", "n_cpus"), ("unknown_one", "unknown_one"), ("omp-nth", "omp-nth"),
    ])
    def test_respells_by_the_table(self, typed, expected):
        assert mriqc_spelling(typed) == expected

    def test_table_is_for_the_pinned_mriqc_version(self):
        # A new MRIQC image needs its parser.py options compared with
        # MRIQC_LONG_OPTIONS before this passes again.
        root = Path(__file__).resolve().parent.parent
        for name in ("Dockerfile", "Singularity"):
            pinned = re.findall(
                r"^From:\s*nipreps/mriqc:(\S+)|^FROM\s+nipreps/mriqc:(\S+)",
                (root / name).read_text(), re.M | re.I)
            versions = {a or b for a, b in pinned}
            assert versions == {MRIQC_OPTIONS_VERSION}, (name, versions)


class TestPassThroughKey:
    def test_copies_and_pickles_keep_the_flag(self):
        key = PassThroughKey("fd_thres", "--fd_thres")
        for clone in (copy.copy(key), copy.deepcopy({key: 1}).popitem()[0],
                      pickle.loads(pickle.dumps(key))):
            assert clone == "fd_thres" and clone.flag == "--fd_thres"
