"""A run that starts MRIQC first clears what an earlier run left for the same
subject and session (#29): IQM JSONs of a run with other modalities would be
converted as this run's, and an earlier nidm.ttl would sit beside a failure.
"""

import json
import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from src.mriqc.mriqc_runner import MRIQCWrapper
from src.run import main


@pytest.fixture
def bids(tmp_path):
    root = tmp_path / "bids"
    for sub in ("01", "02"):
        (root / f"sub-{sub}" / "anat").mkdir(parents=True)
    (root / "dataset_description.json").write_text(
        '{"Name": "test", "BIDSVersion": "1.8.0"}')
    return root


def _put(path, text="earlier"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _run_app(monkeypatch, bids, out, *extra, wrote=("anat/{p}_T1w.json",), exit_code=0):
    """main() with MRIQC replaced by a process that writes ``wrote``.

    Returns the exit code and process_subject's calls, each with the IQM JSONs
    that were on disk when the conversion started."""
    monkeypatch.setattr(
        sys, "argv", ["run.py", str(bids), str(out), "participant", *extra])
    calls = []

    def mriqc(cmd, **kwargs):
        sub = cmd[cmd.index("--participant-label") + 1]
        level, prefix = Path(f"sub-{sub}"), f"sub-{sub}"
        if "--session-id" in cmd:
            ses = cmd[cmd.index("--session-id") + 1]
            level, prefix = level / f"ses-{ses}", f"{prefix}_ses-{ses}"
        for name in wrote:
            _put(Path(cmd[2]) / level / name.format(p=prefix), '{"cjv": 0.4}')
        return subprocess.CompletedProcess(cmd, exit_code, "", "")

    def convert(**kwargs):
        calls.append((kwargs["subject_id"], sorted(
            f.name for f in kwargs["mriqc_dir"].rglob("sub-*.json"))))
        return True

    with patch.object(MRIQCWrapper, "_get_mriqc_version", return_value="25.0.0"), \
            patch("src.mriqc.mriqc_runner.subprocess.run", side_effect=mriqc), \
            patch("src.run.check_csv2nidm_available", return_value=True), \
            patch("src.run.process_subject", side_effect=convert):
        return main(), calls


ONE = ("--participant-label", "01")


def test_iqms_of_an_earlier_run_are_not_converted(monkeypatch, bids, tmp_path):
    out = tmp_path / "out"
    _put(out / "sub-01/mriqc/sub-01/func/sub-01_task-rest_bold.json", "{}")
    _put(out / "sub-01/mriqc/sub-01/ses-1/anat/sub-01_ses-1_T1w.json", "{}")

    ec, calls = _run_app(monkeypatch, bids, out, *ONE)

    assert ec == 0
    assert calls == [("01", ["sub-01_T1w.json"])]


def test_iqms_of_an_earlier_run_do_not_hide_an_mriqc_that_wrote_none(
    monkeypatch, bids, tmp_path
):
    out = tmp_path / "out"
    _put(out / "sub-01/mriqc/sub-01/anat/sub-01_T1w.json", "{}")
    ec, calls = _run_app(monkeypatch, bids, out, *ONE, wrote=())
    assert (ec, calls) == (1, [])


def test_a_failed_run_leaves_no_earlier_nidm_or_report(monkeypatch, bids, tmp_path):
    out = tmp_path / "out"
    nidm = _put(out / "sub-01/nidm.ttl")
    report = _put(out / "sub-01/mriqc/sub-01_T1w.html")
    ec, _ = _run_app(monkeypatch, bids, out, *ONE, wrote=(), exit_code=1)
    assert ec == 1
    assert not nidm.exists()
    assert not report.exists()


def test_the_log_names_what_was_removed(monkeypatch, bids, tmp_path, caplog):
    out = tmp_path / "out"
    nidm = _put(out / "sub-01/nidm.ttl")
    iqm = _put(out / "sub-01/mriqc/sub-01/anat/sub-01_T1w.json", "{}")
    with caplog.at_level(logging.WARNING):
        _run_app(monkeypatch, bids, out, *ONE)
    assert str(nidm) in caplog.text
    assert str(iqm.parents[1]) in caplog.text


def test_a_first_run_logs_no_removal(monkeypatch, bids, tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        ec, _ = _run_app(monkeypatch, bids, tmp_path / "out", *ONE)
    assert ec == 0
    assert "earlier run" not in caplog.text


def test_only_the_jobs_subject_session_and_no_log_is_cleared(
    monkeypatch, bids, tmp_path
):
    out = tmp_path / "out"
    kept = [
        _put(out / "sub-02/nidm.ttl"),
        _put(out / "sub-02/mriqc/sub-02/anat/sub-02_T1w.json", "{}"),
        _put(out / "sub-01/nidm.ttl"),
        _put(out / "sub-01/ses-2/nidm.ttl"),
        # Another session in this session's own MRIQC directory.
        _put(out / "sub-01/ses-1/mriqc/sub-01/ses-2/anat/sub-01_ses-2_T1w.json", "{}"),
        _put(out / "sub-01/ses-1/mriqc/sub-01_ses-10_T1w.html"),
        _put(out / "sub-01/ses-1/mriqc/logs/crash.txt"),
    ]
    gone = _put(out / "sub-01/ses-1/mriqc/sub-01/ses-1/func/sub-01_ses-1_bold.json", "{}")

    ec, _ = _run_app(monkeypatch, bids, out, *ONE, "--session-label", "1")

    assert ec == 0
    assert not gone.exists()
    assert [p for p in kept if not p.exists()] == []


@pytest.mark.parametrize("option", ["--skip-mriqc", "--mriqc-output-dir"])
def test_nothing_is_cleared_when_mriqc_does_not_run(monkeypatch, bids, tmp_path, option):
    out = tmp_path / "out"
    kept = [_put(out / "sub-01/nidm.ttl"),
            _put(out / "sub-01/mriqc/sub-01/anat/sub-01_T1w.json", "{}")]
    extra = [option] + ([str(out / "sub-01/mriqc")] if option != "--skip-mriqc" else [])
    ec, _ = _run_app(monkeypatch, bids, out, *ONE, *extra)
    assert ec == 0
    assert all(p.exists() for p in kept)


@pytest.mark.parametrize("skip_nidm", [False, True])
@pytest.mark.parametrize("session", [None, "1"])
@pytest.mark.parametrize("layout", ["same_dir", "linked_dir", "linked_file", "default"])
def test_an_nidm_ttl_that_is_the_input_is_never_removed(
    monkeypatch, bids, tmp_path, layout, session, skip_nidm
):
    """The NIDM input directory can be the output directory (README), and
    then the subject's nidm.ttl is the user's input, not an earlier result."""
    out = tmp_path / ("NIDM" if layout == "default" else "out")
    level = Path("sub-01") / (f"ses-{session}" if session else "")
    nidm = _put(out / level / "nidm.ttl", "the input")
    extra = list(ONE)
    if session:
        extra += ["--session-label", session]
    if skip_nidm:
        extra += ["--skip-nidm-conversion"]
    if layout == "same_dir":
        extra += ["--nidm-input-dir", str(out)]
    elif layout == "linked_dir":
        (tmp_path / "in").symlink_to(out)
        extra += ["--nidm-input-dir", str(tmp_path / "in")]
    elif layout == "linked_file":
        link = tmp_path / "in" / level / "nidm.ttl"
        link.parent.mkdir(parents=True)
        link.symlink_to(nidm)
        extra += ["--nidm-input-dir", str(tmp_path / "in")]

    _run_app(monkeypatch, bids, out, *extra, wrote=(), exit_code=1)

    assert nidm.read_text() == "the input"


def test_an_input_elsewhere_does_not_protect_the_earlier_output(
    monkeypatch, bids, tmp_path
):
    out = tmp_path / "out"
    nidm = _put(out / "sub-01/nidm.ttl")
    source = _put(tmp_path / "in/sub-01/nidm.ttl", "the input")
    _run_app(monkeypatch, bids, out, *ONE, "--nidm-input-dir", str(tmp_path / "in"),
             wrote=(), exit_code=1)
    assert not nidm.exists()
    assert source.read_text() == "the input"


def test_a_linked_result_loses_the_link_not_its_target(monkeypatch, bids, tmp_path):
    out = tmp_path / "out"
    target = _put(tmp_path / "elsewhere/anat/sub-01_T1w.json", "{}")
    link = out / "sub-01/mriqc/sub-01"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "elsewhere")
    ec, _ = _run_app(monkeypatch, bids, out, *ONE)
    assert ec == 0
    assert not link.is_symlink()
    assert json.loads(target.read_text()) == {}


def test_outputs_that_cannot_be_cleared_fail_that_subject_only(
    monkeypatch, bids, tmp_path, caplog
):
    out = tmp_path / "out"
    _put(out / "sub-01/mriqc/sub-01/anat/sub-01_T1w.json", "{}")
    with patch("src.run.shutil.rmtree", side_effect=PermissionError("read-only")):
        ec, calls = _run_app(monkeypatch, bids, out)
    assert ec == 1
    assert [sub for sub, _ in calls] == ["02"]
    assert "sub-01" in caplog.text and "read-only" in caplog.text


@pytest.mark.parametrize("extra", [
    ("--participant-label", "01/../../../keep"),
    ("--participant-label", "01", "--session-label", "1/../../../../keep"),
])
def test_a_label_with_a_path_in_it_removes_nothing(monkeypatch, bids, tmp_path, extra):
    out = tmp_path / "out"
    kept = [_put(tmp_path / "keep/x"), _put(out / "keep/x"), _put(out / "sub-01/keep/x")]
    (out / "sub-01/mriqc/sub-01/ses-1").mkdir(parents=True)
    (out / "sub-01/ses-1/mriqc/sub-01/ses-1").mkdir(parents=True)
    ec, _ = _run_app(monkeypatch, bids, out, *extra)
    assert ec == 1
    assert all(p.exists() for p in kept)


@pytest.mark.parametrize("flag", [
    "--reports-only", "--reports_only", "--reports", "--dry-run", "--dry_run", "--dry"])
def test_nothing_is_cleared_when_mriqc_computes_nothing(monkeypatch, bids, tmp_path, flag):
    """MRIQC runs no workflow for these, and --reports-only builds its reports
    from the IQM JSONs that are there."""
    out = tmp_path / "out"
    kept = [_put(out / "sub-01/nidm.ttl"),
            _put(out / "sub-01/mriqc/sub-01/anat/sub-01_T1w.json", "{}"),
            _put(out / "sub-01/mriqc/sub-01_T1w.html")]
    ec, calls = _run_app(monkeypatch, bids, out, *ONE, flag, wrote=())
    assert ec == 0
    assert calls == [("01", ["sub-01_T1w.json"])]
    assert all(p.exists() for p in kept)


def test_nothing_is_cleared_when_mriqc_cannot_be_started(monkeypatch, bids, tmp_path):
    out = tmp_path / "out"
    kept = [_put(out / "sub-01/nidm.ttl"),
            _put(out / "sub-01/mriqc/sub-01/anat/sub-01_T1w.json", "{}")]
    broken = _put(tmp_path / "filter.json", "{not json")
    ec, calls = _run_app(monkeypatch, bids, out, *ONE, "--max-voxel-size", "2",
                         "--bids-filter-file", str(broken))
    assert (ec, calls) == (1, [])
    assert all(p.exists() for p in kept)


def test_a_removal_that_fails_midway_is_logged_and_leaves_no_nidm(
    monkeypatch, bids, tmp_path, caplog
):
    """What is left of the earlier results no longer matches the nidm.ttl."""
    out = tmp_path / "out"
    nidm = _put(out / "sub-01/nidm.ttl")
    results = _put(out / "sub-01/mriqc/sub-01/anat/sub-01_T1w.json", "{}").parents[1]
    with patch("src.run.shutil.rmtree", side_effect=PermissionError("read-only")), \
            caplog.at_level(logging.WARNING):
        ec, _ = _run_app(monkeypatch, bids, out, *ONE)
    assert ec == 1
    assert not nidm.exists()
    assert f"Removing {results}" in caplog.text


@pytest.mark.parametrize("linked", ["mriqc", "mriqc/sub-01"])
def test_results_behind_a_link_out_of_the_subject_directory_are_not_removed(
    monkeypatch, bids, tmp_path, caplog, linked
):
    out, shared = tmp_path / "out", tmp_path / "shared"
    inner = "sub-01/ses-1" if linked == "mriqc" else "ses-1"
    kept = _put(shared / inner / "func/sub-01_ses-1_bold.json", "{}")
    link = out / "sub-01/ses-1" / linked
    link.parent.mkdir(parents=True)
    link.symlink_to(shared)
    nidm = _put(out / "sub-01/ses-1/nidm.ttl")
    ec, calls = _run_app(monkeypatch, bids, out, *ONE, "--session-label", "1")
    assert (ec, calls) == (1, [])
    assert kept.exists() and nidm.exists()
    assert str(shared) in caplog.text


def test_an_output_directory_reached_through_a_link_is_cleared(monkeypatch, bids, tmp_path):
    (tmp_path / "real").mkdir()
    out = tmp_path / "out"
    out.symlink_to(tmp_path / "real")
    nidm = _put(out / "sub-01/nidm.ttl")
    ec, _ = _run_app(monkeypatch, bids, out, *ONE)
    assert ec == 0
    assert not nidm.exists()


@pytest.mark.parametrize("extra", [
    ("--participant-label", "sub-sub-01"),
    ("--participant-label", "01", "--session-label", "ses-ses-1"),
])
def test_a_doubled_label_prefix_removes_nothing(monkeypatch, bids, tmp_path, extra):
    """The output path drops both prefixes and the input lookup only one, so
    the two would not agree on whose nidm.ttl it is."""
    out = tmp_path / "out"
    kept = [_put(out / "sub-01/nidm.ttl"), _put(out / "sub-01/ses-1/nidm.ttl")]
    ec, _ = _run_app(monkeypatch, bids, out, *extra, "--nidm-input-dir", str(out))
    assert ec == 1
    assert all(p.exists() for p in kept)
