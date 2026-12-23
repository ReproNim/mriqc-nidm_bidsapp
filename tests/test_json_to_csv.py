"""
Unit tests for json_to_csv module

Tests the MRIQC JSON to CSV conversion functionality.
"""

import json
import logging
import shutil
import tempfile
from pathlib import Path

import pandas as pd
import pytest
import rdflib

from src.nidm_converter.json_to_csv import (
    IMAGE_ENTITIES,
    combine_iqm_csvs,
    convert_mriqc_json_to_csv,
    create_software_metadata_csv,
    extract_bids_info,
    extract_bids_name,
    extract_image_entities,
    extract_session_label,
    remove_keys,
)
from src.nidm_converter.csv_to_nidm import convert_csv_to_nidm
from src.nidm_converter.data import get_mriqc_dictionary


# Fixtures
@pytest.fixture
def sample_mriqc_json():
    """Sample MRIQC JSON data structure"""
    return {
        "bids_meta": {
            "subject": "01",
            "datatype": "anat",
            "modality": "T1w",
        },
        "provenance": {
            "software": "mriqc",
            "version": "23.1.0",
            "md5sum": "abc123",
        },
        "cjv": 0.35,
        "cnr": 3.2,
        "efc": 0.58,
        "fber": 12000.5,
        "qi_1": 0.0,
        "qi_2": 0.0,
        "size_x": 256,
        "size_y": 256,
        "size_z": 176,
        "spacing_x": 1.0,
        "spacing_y": 1.0,
        "spacing_z": 1.0,
        "snr_total": 8.5,
    }


@pytest.fixture
def logger():
    """Test logger"""
    logger = logging.getLogger("test_json_to_csv")
    logger.setLevel(logging.DEBUG)
    return logger


# Tests for remove_keys
def test_remove_keys_single():
    """Test removing a single key"""
    data = {"a": 1, "b": 2, "c": 3}
    result = remove_keys(data, ["b"])
    assert result == {"a": 1, "c": 3}


def test_remove_keys_multiple():
    """Test removing multiple keys"""
    data = {"a": 1, "b": 2, "c": 3, "d": 4}
    result = remove_keys(data, ["b", "d"])
    assert result == {"a": 1, "c": 3}


def test_remove_keys_nonexistent():
    """Test removing non-existent keys (should not error)"""
    data = {"a": 1, "b": 2}
    result = remove_keys(data, ["c", "d"])
    assert result == {"a": 1, "b": 2}


def test_remove_keys_empty_list():
    """Test with empty removal list"""
    data = {"a": 1, "b": 2}
    result = remove_keys(data, [])
    assert result == {"a": 1, "b": 2}


# Tests for create_software_metadata_csv
def test_create_software_metadata_csv_with_provenance(sample_mriqc_json, logger):
    """Test software metadata creation with provenance data"""
    with tempfile.TemporaryDirectory() as tmpdir:
        csv_path = Path(tmpdir) / "test.csv"
        metadata_path = create_software_metadata_csv(
            sample_mriqc_json, csv_path, logger
        )

        # Check file was created
        assert metadata_path.exists()
        assert metadata_path.name == "test_software_metadata.csv"

        # Read and verify contents
        df = pd.read_csv(metadata_path)
        assert len(df) == 1
        assert df["title"][0] == "mriqc"
        assert df["version"][0] == "23.1.0"
        assert "mriqc" in df["description"][0].lower()
        assert df["url"][0] == "https://mriqc.readthedocs.io/en/stable/"
        assert "SCR_022942" in df["ID"][0]


def test_create_software_metadata_csv_without_provenance(logger):
    """Test software metadata creation without provenance (uses defaults)"""
    data = {"some_metric": 1.5}  # No provenance field

    with tempfile.TemporaryDirectory() as tmpdir:
        csv_path = Path(tmpdir) / "test.csv"
        metadata_path = create_software_metadata_csv(data, csv_path, logger)

        # Check file was created with defaults
        df = pd.read_csv(metadata_path)
        assert df["title"][0] == "mriqc"
        assert df["version"][0] == "unknown"


# Tests for extract_bids_info
def test_extract_bids_info_from_bids_meta(sample_mriqc_json, logger):
    """Test BIDS info extraction from bids_meta field"""
    json_path = Path("sub-01_ses-02_T1w.json")
    subj, ses, task, run = extract_bids_info(json_path, sample_mriqc_json, logger)

    assert subj == "01"  # From bids_meta
    assert ses == "02"  # From filename
    assert task == "None"  # Anatomical data
    assert run == ""


def test_extract_bids_info_from_filename_only(logger):
    """Test BIDS info extraction from filename (no bids_meta)"""
    json_path = Path("sub-99_ses-03_task-rest_run-1_bold.json")
    data = {}  # No bids_meta

    subj, ses, task, run = extract_bids_info(json_path, data, logger)

    assert subj == "99"
    assert ses == "03"
    assert task == "rest"
    assert run == "1"


def test_extract_bids_info_minimal_filename(logger):
    """Test with minimal filename (just subject)"""
    json_path = Path("sub-42_T1w.json")
    data = {}

    subj, ses, task, run = extract_bids_info(json_path, data, logger)

    assert subj == "42"
    assert ses == ""  # No session in the name: none is made up
    assert task == "None"  # Anatomical data (T1w) has task="None"
    assert run == ""


def test_extract_bids_info_from_path_with_session(logger):
    """Test extraction when session is in path"""
    json_path = Path("/data/BIDS/sub-01/ses-baseline/anat/sub-01_T1w.json")
    data = {}

    subj, ses, task, run = extract_bids_info(json_path, data, logger)

    assert subj == "01"
    assert ses == "baseline"


@pytest.mark.parametrize(
    "path, label",
    [
        # A directory that is not the image's own session directory
        ("/x/ses-pilot/sub-01_T1w.json", None),
        ("/x/ses-pilot/sub-01/anat/sub-01_T1w.json", None),
        ("/x/sub-02/ses-pilot/anat/sub-01_T1w.json", None),
        ("/x/sub-01/ses-pilot/mriqc/sub-01_T1w.json", None),
        # The filename decides over any directory
        ("/x/ses-pilot/sub-01/ses-2/anat/sub-01_ses-2_T1w.json", "2"),
        ("sub-01/ses-1/anat/sub-01_ses-2_T1w.json", "2"),
        # The image's own BIDS directories
        ("/x/ses-pilot/sub-01/ses-3/func/sub-01_task-rest_bold.json", "3"),
        # Not a ses entity
        ("sub-01_task-xses-1_bold.json", None),
    ],
)
def test_session_label_is_the_same_from_both_functions(path, label, logger):
    assert extract_session_label(Path(path)) == label
    assert extract_bids_info(Path(path), {}, logger)[1] == (label or "")


# Tests for convert_mriqc_json_to_csv (main function)
def test_convert_mriqc_json_to_csv_success(sample_mriqc_json, logger):
    """Test full conversion pipeline"""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create test JSON file
        json_file = Path(tmpdir) / "sub-01_ses-01_T1w.json"
        with open(json_file, "w") as f:
            json.dump(sample_mriqc_json, f)

        # Convert
        output_csv = Path(tmpdir) / "output.csv"
        csv_path, metadata_path = convert_mriqc_json_to_csv(
            json_file, output_csv, logger
        )

        # Verify outputs exist
        assert csv_path.exists()
        assert metadata_path.exists()

        # Verify CSV contents (read with string dtypes for BIDS identifiers)
        # keep_default_na=False prevents pandas from interpreting "None" string as NaN
        df = pd.read_csv(
            csv_path,
            dtype={"subject_id": str, "ses": str, "task": str, "run": str},
            keep_default_na=False,
        )
        assert len(df) == 1

        # Check required NIDM fields were added
        assert "subject_id" in df.columns
        assert "ses" in df.columns
        assert "task" in df.columns
        assert "run" in df.columns
        assert "source_url" in df.columns

        assert df["subject_id"][0] == "01"
        assert df["ses"][0] == "01"
        assert df["task"][0] == "None"  # Anatomical data (T1w) has task="None"

        # Check unwanted fields were removed
        assert "bids_meta" not in df.columns
        assert "provenance" not in df.columns
        assert "qi_1" not in df.columns
        assert "qi_2" not in df.columns
        assert "size_x" not in df.columns

        # Check metrics are preserved
        assert "cjv" in df.columns
        assert "cnr" in df.columns
        assert df["cjv"][0] == 0.35
        assert df["cnr"][0] == 3.2


def test_convert_mriqc_json_to_csv_file_not_found(logger):
    """Test error handling for missing JSON file"""
    with tempfile.TemporaryDirectory() as tmpdir:
        json_file = Path(tmpdir) / "nonexistent.json"
        output_csv = Path(tmpdir) / "output.csv"

        with pytest.raises(FileNotFoundError):
            convert_mriqc_json_to_csv(json_file, output_csv, logger)


def test_convert_mriqc_json_to_csv_invalid_json(logger):
    """Test error handling for malformed JSON"""
    with tempfile.TemporaryDirectory() as tmpdir:
        json_file = Path(tmpdir) / "invalid.json"

        # Create invalid JSON file
        with open(json_file, "w") as f:
            f.write("{ invalid json }")

        output_csv = Path(tmpdir) / "output.csv"

        with pytest.raises(json.JSONDecodeError):
            convert_mriqc_json_to_csv(json_file, output_csv, logger)


def test_convert_mriqc_json_to_csv_functional_data(logger):
    """Test conversion with functional (BOLD) data"""
    func_data = {
        "bids_meta": {
            "subject": "02",
            "datatype": "func",
            "modality": "bold",
        },
        "provenance": {
            "software": "mriqc",
            "version": "23.1.0",
        },
        "fd_mean": 0.25,
        "dvars_std": 1.5,
        "tsnr": 45.2,
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        json_file = Path(tmpdir) / "sub-02_task-rest_run-2_bold.json"
        with open(json_file, "w") as f:
            json.dump(func_data, f)

        output_csv = Path(tmpdir) / "output.csv"
        csv_path, _ = convert_mriqc_json_to_csv(json_file, output_csv, logger)

        df = pd.read_csv(
            csv_path,
            dtype={"subject_id": str, "ses": str, "task": str, "run": str},
            keep_default_na=False,
        )
        assert df["subject_id"][0] == "02"
        assert df["task"][0] == "rest"
        assert df["run"][0] == "2"
        assert "fd_mean" in df.columns
        assert "dvars_std" in df.columns


def test_convert_mriqc_json_to_csv_creates_default_logger():
    """Test that conversion works without providing a logger"""
    sample_data = {
        "provenance": {"software": "mriqc", "version": "23.1.0"},
        "cjv": 0.35,
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        json_file = Path(tmpdir) / "sub-01_T1w.json"
        with open(json_file, "w") as f:
            json.dump(sample_data, f)

        output_csv = Path(tmpdir) / "output.csv"

        # Call without logger - should create default
        csv_path, _ = convert_mriqc_json_to_csv(json_file, output_csv)

        assert csv_path.exists()


def test_convert_preserves_all_metrics(sample_mriqc_json, logger):
    """Test that all valid metrics are preserved in output"""
    with tempfile.TemporaryDirectory() as tmpdir:
        json_file = Path(tmpdir) / "sub-01_T1w.json"
        with open(json_file, "w") as f:
            json.dump(sample_mriqc_json, f)

        output_csv = Path(tmpdir) / "output.csv"
        csv_path, _ = convert_mriqc_json_to_csv(json_file, output_csv, logger)

        df = pd.read_csv(csv_path)

        # Check all metrics are present
        expected_metrics = ["cjv", "cnr", "efc", "fber", "snr_total"]
        for metric in expected_metrics:
            assert metric in df.columns
            assert df[metric][0] == sample_mriqc_json[metric]


# Image entities that tell apart several images of one subject/session/run.
# ABIDE II UCLA_Long, for example, has both sub-X_ses-N_run-1_T1w and
# sub-X_ses-N_acq-hires_run-1_T1w in each session; MRIQC rates both.
def test_extract_image_entities_reads_acq_rec_ce():
    """acq, rec and ce are read from the IQM filename"""
    entities = extract_image_entities(
        Path("sub-01_ses-1_acq-hires_ce-gad_rec-norm_run-1_T1w.json")
    )
    assert entities == {"acq": "hires", "ce": "gad", "rec": "norm"}


def test_extract_image_entities_absent_are_empty():
    """Entities missing from the filename are empty, like run"""
    entities = extract_image_entities(Path("sub-01_ses-1_run-1_T1w.json"))
    assert entities == {"acq": "", "ce": "", "rec": ""}


def test_extract_image_entities_ignores_lookalike_substrings():
    """Only a whole "_acq-" entity counts, not "acq-" inside another value"""
    entities = extract_image_entities(Path("sub-01_task-xacq-1_bold.json"))
    assert entities["acq"] == ""


# The session of an IQM file decides which session's nidm.ttl may hold it.
def test_extract_session_label_reads_the_filename():
    """The ses entity of the filename, not a ses- directory above it"""
    path = Path("out/sub-01/ses-1/mriqc/sub-01/ses-2/anat/sub-01_ses-2_T1w.json")
    assert extract_session_label(path) == "2"


def test_extract_session_label_absent_is_none():
    """A filename without a ses entity has no session"""
    assert extract_session_label(Path("ses-1/anat/sub-01_T1w.json")) is None


def test_extract_session_label_ignores_lookalike_substrings():
    """Only a whole "_ses-" entity counts"""
    assert extract_session_label(Path("sub-01_task-xses-1_bold.json")) is None


def _write_iqm_pair(tmpdir, sample):
    """Two IQM JSONs for the same sub/ses/run, one with acq-hires."""
    paths = []
    for name, cjv in [
        ("sub-01_ses-1_run-1_T1w", 0.111),
        ("sub-01_ses-1_acq-hires_run-1_T1w", 0.999),
    ]:
        data = dict(sample, cjv=cjv)
        path = Path(tmpdir) / f"{name}.json"
        path.write_text(json.dumps(data))
        paths.append(path)
    return paths


def test_acq_variants_of_one_run_stay_distinct_records(sample_mriqc_json, logger):
    """Two images differing only in acq give two distinguishable rows"""
    with tempfile.TemporaryDirectory() as tmpdir:
        rows = []
        for json_file in _write_iqm_pair(tmpdir, sample_mriqc_json):
            csv_path, _ = convert_mriqc_json_to_csv(
                json_file, json_file.with_suffix(".csv"), logger
            )
            rows.append(pd.read_csv(csv_path, dtype=str, keep_default_na=False))
        df = pd.concat(rows, ignore_index=True)

        key = ["subject_id", "ses", "task", "run", "acq", "rec", "ce"]
        assert not df.duplicated(subset=key).any()
        assert list(df["acq"]) == ["", "hires"]
        assert list(df["cjv"]) == ["0.111", "0.999"]


# Images of one run that differ only in an entity outside IMAGE_ENTITIES:
# multi-echo BOLD, MP2RAGE inversions and parts, phase-encoding directions.
ENTITY_VARIANTS = {
    "echo": ["sub-01_ses-1_task-rest_echo-1_bold",
             "sub-01_ses-1_task-rest_echo-2_bold"],
    "inv": ["sub-01_ses-1_inv-1_part-mag_MP2RAGE",
            "sub-01_ses-1_inv-2_part-mag_MP2RAGE"],
    "part": ["sub-01_ses-1_inv-1_part-mag_MP2RAGE",
             "sub-01_ses-1_inv-1_part-phase_MP2RAGE"],
    "dir": ["sub-01_ses-1_task-rest_dir-AP_bold",
            "sub-01_ses-1_task-rest_dir-PA_bold"],
}


def _iqm_rows(tmpdir, sample, stems, logger):
    """Convert one IQM JSON per stem and stack the rows as text."""
    rows = []
    for stem in stems:
        json_file = Path(tmpdir) / f"{stem}.json"
        json_file.write_text(json.dumps(sample))
        csv_path, _ = convert_mriqc_json_to_csv(
            json_file, json_file.with_suffix(".csv"), logger
        )
        rows.append(pd.read_csv(csv_path, dtype=str, keep_default_na=False))
    return pd.concat(rows, ignore_index=True)


@pytest.mark.parametrize("entity", sorted(ENTITY_VARIANTS))
def test_entity_variants_of_one_run_get_their_own_bids_name(
    sample_mriqc_json, logger, entity
):
    """Images differing only in echo, inv, part or dir stay distinct records"""
    stems = ENTITY_VARIANTS[entity]
    with tempfile.TemporaryDirectory() as tmpdir:
        df = _iqm_rows(tmpdir, sample_mriqc_json, stems, logger)

    assert list(df["bids_name"]) == stems
    key = ["subject_id", "ses", "task", "run", *IMAGE_ENTITIES, "bids_name"]
    assert not df.duplicated(subset=key).any()


def test_extract_bids_name_is_the_filename_without_json():
    """Every entity and the suffix are kept; the directory is dropped"""
    path = Path("out/sub-01/ses-1/func/sub-01_ses-1_task-rest_echo-2_bold.json")
    assert extract_bids_name(path) == "sub-01_ses-1_task-rest_echo-2_bold"


def test_bids_name_has_a_string_dictionary_row():
    """bids_name is annotated, as a string, like the other identifying columns"""
    dictionary = pd.read_csv(get_mriqc_dictionary(), dtype=str)
    row = dictionary[dictionary["source_variable"] == "bids_name"]
    assert len(row) == 1
    assert row["valueType"].iloc[0] == "http://www.w3.org/2001/XMLSchema#string"


def test_every_annotated_column_is_in_data_dictionary(sample_mriqc_json, logger):
    """csv2nidm prompts on stdin for any column missing from the dictionary.

    Under a container or BABS job there is no stdin, so an unmapped column
    makes csv2nidm exit with EOFError and the image's IQMs are lost.
    """
    # Columns csv2nidm handles itself: the subject id is mapped automatically
    # and -derivative consumes ses/task/run/source_url.
    handled_by_csv2nidm = {"subject_id", "ses", "task", "run", "source_url"}
    dictionary = pd.read_csv(get_mriqc_dictionary())
    with tempfile.TemporaryDirectory() as tmpdir:
        json_file = Path(tmpdir) / "sub-01_ses-1_acq-hires_run-1_T1w.json"
        json_file.write_text(json.dumps(sample_mriqc_json))
        csv_path, _ = convert_mriqc_json_to_csv(
            json_file, Path(tmpdir) / "out.csv", logger
        )
        columns = set(pd.read_csv(csv_path).columns) - handled_by_csv2nidm
    assert columns <= set(dictionary["source_variable"])


@pytest.mark.skipif(
    shutil.which("csv2nidm") is None, reason="csv2nidm (PyNIDM) not installed"
)
def test_acq_label_reaches_nidm(sample_mriqc_json, logger):
    """The acquisition label is recorded on the image's NIDM derivative"""
    with tempfile.TemporaryDirectory() as tmpdir:
        json_file = Path(tmpdir) / "sub-01_ses-1_acq-hires_run-1_T1w.json"
        json_file.write_text(json.dumps(sample_mriqc_json))
        csv_path, software_csv = convert_mriqc_json_to_csv(
            json_file, Path(tmpdir) / "out.csv", logger
        )
        ttl = Path(tmpdir) / "nidm.ttl"
        assert convert_csv_to_nidm(
            csv_file=csv_path,
            dictionary_csv=get_mriqc_dictionary(),
            software_metadata_csv=software_csv,
            output_ttl=ttl,
            logger=logger,
        )
        text = ttl.read_text()
    assert 'nidm:sourceVariable "acq"' in text
    assert '"hires"' in text


@pytest.mark.skipif(
    shutil.which("csv2nidm") is None, reason="csv2nidm (PyNIDM) not installed"
)
def test_bids_name_reaches_nidm_as_a_string(sample_mriqc_json, logger):
    """Each record carries its image's BIDS name as an xsd:string literal"""
    stem = "sub-01_ses-1_task-rest_echo-2_bold"
    with tempfile.TemporaryDirectory() as tmpdir:
        json_file = Path(tmpdir) / f"{stem}.json"
        json_file.write_text(json.dumps(sample_mriqc_json))
        csv_path, software_csv = convert_mriqc_json_to_csv(
            json_file, Path(tmpdir) / "out.csv", logger
        )
        ttl = Path(tmpdir) / "nidm.ttl"
        assert convert_csv_to_nidm(
            csv_file=csv_path,
            dictionary_csv=get_mriqc_dictionary(),
            software_metadata_csv=software_csv,
            output_ttl=ttl,
            logger=logger,
        )
        g = rdflib.Graph()
        g.parse(ttl, format="turtle")

    nidm = rdflib.Namespace("http://purl.org/nidash/nidm#")
    predicates = [
        de for de, var in g.subject_objects(nidm.sourceVariable)
        if str(var) == "bids_name"
    ]
    assert len(predicates) == 1
    assert g.value(predicates[0], nidm.valueType) == rdflib.XSD.string
    values = list(g.objects(None, predicates[0]))
    assert [str(v) for v in values] == [stem]
    assert values[0].datatype in (None, rdflib.XSD.string)


def test_combine_iqm_csvs_stacks_rows_as_text(tmp_path, logger):
    """Anat and func rows share one CSV; identifiers stay as written"""
    anat = tmp_path / "anat.csv"
    anat.write_text("cjv,subject_id,ses,task,run,acq\n0.5,01,1,None,1,hires\n")
    func = tmp_path / "func.csv"
    func.write_text("fd_mean,subject_id,ses,task,run,acq\n0.1,01,1,rest,1,\n")

    out = combine_iqm_csvs([anat, func], tmp_path / "all.csv", logger)

    df = pd.read_csv(out, dtype=str, keep_default_na=False)
    assert len(df) == 2
    assert list(df["subject_id"]) == ["01", "01"]
    assert list(df["task"]) == ["None", "rest"]
    assert list(df["cjv"]) == ["0.5", ""]
    assert list(df["fd_mean"]) == ["", "0.1"]
