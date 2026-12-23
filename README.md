# MRIQC-NIDM BIDS App

A BIDS App that runs MRIQC quality control on neuroimaging data and converts the outputs to NIDM (Neuroimaging Data Model) format for improved interoperability and integration with existing analysis provenance graphs.

## Main Features

- **MRIQC Execution**: Runs MRIQC quality control on BIDS neuroimaging datasets
- **NIDM Conversion**: Converts MRIQC JSON outputs to NIDM format (TTL/JSON-LD)
- **NIDM Augmentation**: Can augment existing NIDM files with new MRIQC metrics
- **Multi-session Support**: Handles both single and multi-session datasets
- **Standards Compliant**: Follows BIDS App specification and BIDS derivatives structure

## Repository Structure

```
.
├── src/
│   ├── __init__.py                   # Package version and metadata
│   ├── run.py                        # CLI entry point
│   ├── utils.py                      # Utility functions
│   ├── validators.py                 # Input validation
│   ├── check_pynidm.py               # PyNIDM version and build check
│   ├── mriqc/                        # MRIQC wrapper module
│   │   ├── crashes.py                # Name the image MRIQC could not rate
│   │   ├── inputs.py                 # --max-voxel-size gate on T1w/T2w inputs
│   │   └── mriqc_runner.py           # MRIQC execution wrapper
│   └── nidm_converter/               # NIDM conversion package
│       ├── nidm_converter.py         # NIDM detection and copying
│       ├── json_to_csv.py            # MRIQC JSON to CSV conversion
│       ├── csv_to_nidm.py            # CSV to NIDM wrapper
│       ├── nidm_merge.py             # Attach IQM records to an input NIDM
│       ├── nidm_utils.py             # NIDM utilities
│       └── data/                     # Data files
│           ├── mriqc_dictionary_v1.csv
│           └── mriqc_software_metadata.csv
├── tests/                            # Comprehensive test suite
├── setup.py                          # Package configuration
├── setup.cfg                         # Package metadata and tool settings
├── MANIFEST.in                       # Files added to the source distribution
├── VERSION                           # App and MRIQC versions
├── LICENSE                           # License
├── requirements.txt                  # Python dependencies
├── Singularity                       # Singularity/Apptainer definition
└── Dockerfile                        # Docker definition
```

## Naming Conventions

This repository uses consistent naming:
- **Repository name:** `mriqc-nidm_bidsapp` (this GitHub repository)
- **Package name:** `mriqc-nidm` (installed via pip)
- **CLI command:** `mriqc-nidm` (shorter for usability)
- **Output directory:** `sub-{id}/` per subject, directly in the output folder
- **Container name:** `mriqc-nidm_bidsapp-<version>`

The package name (`mriqc-nidm`) is shorter for usability, while output directory matches repository name.

## Installation

### Using Apptainer

1. Build the container:
```bash
apptainer build --fakeroot --build-arg GIT_COMMIT=$(git rev-parse HEAD) mriqc-nidm_bidsapp.sif Singularity
```

> **Building on a cluster:** if your site's apptainer module exports
> `APPTAINER_BINDPATH` (MIT ORCD sets `/orcd,/nfs`), unset it for the build.
> Those paths exist on the host but not inside the base image, so `%post` dies
> with `destination /nfs doesn't exist in container`. It is only needed at run
> time:
> ```bash
> env -u APPTAINER_BINDPATH apptainer build --fakeroot --build-arg GIT_COMMIT=$(git rev-parse HEAD) mriqc-nidm_bidsapp.sif Singularity
> ```

2. Run the container — the first positional argument is the **BIDS** directory:
```bash
apptainer run -B $PWD mriqc-nidm_bidsapp.sif \
  /path/to/bids /path/to/output participant --participant-label 01
```

### Using Docker

1. Build the container:
```bash
docker build --build-arg GIT_COMMIT=$(git rev-parse HEAD) -t mriqc-nidm_bidsapp .
```

2. Run the container:
```bash
docker run -v /path/to/mriqc/output:/data -v /path/to/output:/out mriqc-nidm_bidsapp /data /out participant
```

## Usage

The app runs MRIQC quality control and converts outputs to NIDM format. It can augment existing NIDM files with MRIQC metrics, making it suitable for integrating QC data into existing analysis provenance graphs.

```bash
mriqc-nidm <bids_dir> <output_dir> participant \
  --participant-label <subject_id> \
  --nidm-input-dir <nidm_dir> \
  [options]

### Required Arguments

- `bids_dir`: Path to BIDS dataset directory
- `output_dir`: Path to output directory
- `analysis_level`: Must be `participant`
- `--participant-label`: Subject ID(s) to process (without 'sub-' prefix)
- `--nidm-input-dir`: Directory containing existing NIDM files to augment

An empty value for `bids_dir`, `output_dir`, `--mriqc-output-dir` or
`--nidm-input-dir` (for example an unset variable in a job script) is a usage
error (status 2). It is not read as the current directory; name that as `.`.

### Optional Arguments

- `--session-label`: Session label(s) to process (without 'ses-' prefix)
- `--skip-mriqc`: Skip MRIQC execution, use existing output
- `--mriqc-output-dir`: Use existing MRIQC output directory
- `--skip-nidm-conversion`: Run MRIQC only, skip NIDM conversion. When the
  app runs MRIQC, required to name `dwi` in MRIQC's `-m`/`--modalities`; see [Diffusion (dwi) images](#diffusion-dwi-images)
- `--max-voxel-size`: Leave out T1w/T2w images with any voxel dimension
  above this, in mm (off by default); see [Anatomical images MRIQC cannot rate](#anatomical-images-mriqc-cannot-rate)
- `-v, --verbose`: Enable verbose output
- `--version`: Show version information

Other options go to MRIQC. A name MRIQC defines with the other of dash and
underscore is respelled (`--omp_nthreads` is sent as `--omp-nthreads`,
`--fd-thres` as `--fd_thres`) and values are sent as typed. `--participant-label`
and `--session-label` belong to this app, so MRIQC's `--participant_label(s)`
and `--session-id` are refused with a usage error, also with `--skip-mriqc`.

### Output Structure

Everything this app produces for a subject lives under that subject's own
directory, with `nidm.ttl` beside the analysis results:

```
output_dir/
├── dataset_description.json     # derivative root, written once
└── sub-{id}/                    # [/ses-{label}/] when --session-label is given
    ├── nidm.ttl                 # input NIDM + this app's MRIQC metrics
    ├── processing_summary.json  # images left out (crash containment, --max-voxel-size, dwi IQMs)
    └── mriqc/                   # MRIQC outputs (IQM JSON, HTML reports, logs)
        └── sub-{id}/
            └── [ses-{label}/]
                └── {anat,func}/*.json
```

The NIDM product is **always** named `nidm.ttl`. Subject identity is carried by
the containing directory, never by the filename — this is what lets outputs from
several apps merge into one study-wide derivative tree without collisions. It
matches the sibling `freesurfer-nidm` and `fsl-nidm` BIDSapps.

`dataset_description.json` sits at the derivative root, deliberately *outside*
the per-subject directory: under BABS that directory is what gets zipped and
shipped, so a copy inside it would be duplicated into every subject's zip.

The app never modifies the content of an input NIDM file. It writes the result
to a temporary file in the subject directory and renames it to `nidm.ttl`
(`os.replace`) only after checking that it holds one IQM record per IQM JSON.
When the NIDM input directory is the output directory, the input found is the
subject's `nidm.ttl` itself, and that rename replaces it with the new file; if
it was a symlink (e.g. a git-annex file in a datalad dataset), the link is
replaced and the file it pointed to is left as it was. That works once: a
re-run in this layout fails, because its input is then the earlier run's
output, which already holds this app's IQM records, and the record check finds
two records per IQM JSON (`... 2 records in NIDM`). Keep the input NIDM in a
directory of its own (`<bids_dir>/../NIDM` or `--nidm-input-dir`) and write the
output elsewhere; to re-run in place, first put the original input NIDM back
as `nidm.ttl`. A job that fails in
csv2nidm, in linking the IQM records to the input NIDM, or in the record check
writes no `nidm.ttl`; whether one from an earlier run in the same directory is
still there depends on whether MRIQC was started, see
[below](#re-running-into-an-existing-output-directory). When only some IQM JSONs cannot be read, the records of
the others are written and the job still fails; see below for when a job fails.

Each image MRIQC rates gets its own record of IQMs in `nidm.ttl`. Besides
subject, session, task and run, a record carries the image's BIDS `acq`, `ce`
and `rec` labels when its filename has them, and always its full BIDS name as
`bids_name`: the image's filename without directory or extension, e.g.
`sub-X_ses-1_task-rest_echo-2_bold`. MRIQC names each IQM JSON after the image
it rated, so `bids_name` is the IQM JSON's filename without `.json`. It tells
apart images of one run that differ in any entity, including those that have
no column of their own (`echo`, `inv`, `part`, `dir`, `mt`, `flip`, `chunk`).
These columns are annotated as strings
in `mriqc_dictionary_v1.csv`; csv2nidm needs a dictionary row for every IQM
CSV column it annotates, and stops to prompt on stdin for any column without
one.

#### Anatomical images MRIQC cannot rate

MRIQC 25 stops with "Input inhomogeneity-corrected data seem empty" when the
tissue segmentation of a T1w or T2w image finds no white matter it is
confident about, and without the containment below the whole session then
fails, functional runs included. An image whose contrast it cannot separate
into tissues can do that, and so can a thin slab. ABIDE II UCLA_Long's
`acq-hires` T1w (1.5 x 1.5 x 4 mm) is one: it fails because of its contrast,
not its voxel size, while the same session's 1 mm T1w is rated.

**After the fact.** MRIQC cannot be told in advance to skip such an image, so
when it fails the app reads the crashfiles that run wrote under its output
`logs/`, which name the image the exception text does not, and runs the
session again once without it. The session keeps the IQMs of its other
images, and `processing_summary.json` records the exclusion under
`inputs_mriqc_could_not_rate`. This needs no flag and is always on.

Nothing is left out on a guess. A crashfile of some other failure, one naming
a path that is not a file in this dataset, one left behind by an earlier run
(only the crashfiles the attempt itself added are read), a `.pklz` crashfile,
which is a pickle and is reported rather than read, images that no BIDS
entity can tell from the ones to keep, and a session with nothing left to rate
once the image is out all leave the subject failed, as it was before. The
rerun is made at most once. When the first attempt crashed this way on two
images, both are left out of it. If MRIQC stopped before reaching the second,
the rerun crashes on that one and the subject fails.

**In advance.** When a dataset's failing images are its thick-slice ones,
`--max-voxel-size` leaves them out before MRIQC starts, which saves the
failed pass (off by default; use 2 for UCLA_Long, the limit the sibling ANTs
and FreeSurfer apps use). Voxel size is a proxy for the cause rather than the
cause, so it can also exclude an image MRIQC would have rated. The app then
reads the header of every T1w and T2w image of the subject or session and
leaves out any with a voxel dimension above the limit:

- Only the modalities MRIQC is asked to run (`-m`/`--modalities`, default
  all) are checked, and with a filter file of your own only the images it
  selects.
- If some images of a suffix are within the limit, MRIQC gets a
  `--bids-filter-file` that selects exactly those, checked with pybids the
  way MRIQC queries it. For that suffix your filter is kept and narrowed by
  BIDS entities; your filters for other suffixes are passed on unchanged.
  A `--run-id` you pass is written into that filter file rather than given
  to MRIQC, which would otherwise apply it over the filter. If no BIDS
  entity can tell the images within the limit from the others, the subject
  fails, naming them.
- If no image of a suffix is within the limit, that suffix is removed from
  MRIQC's `--modalities`, and the session gets IQMs for its other images
  only. If MRIQC would then have no image left to rate, the subject fails
  without starting MRIQC, with an error naming the images that were too
  coarse. A bold or dwi series too short for MRIQC (which drops them after
  selecting) still counts as an image left, so MRIQC starts and fails.
- A T1w or T2w git-annex file whose content has not been fetched (a broken
  symlink, or a pointer file in an unlocked dataset) fails the subject; run
  `datalad get` first. BABS fetches the
  subject before running the app.
- With a filter file that sets `session` for any modality, MRIQC drops the
  session from every modality's query, which the check does not model: an
  image of another session can then reach MRIQC unchecked.

The images left out, with their voxel sizes, are listed in
`sub-{id}/[ses-{label}/]processing_summary.json` under `inputs_too_coarse`,
images whose header could not be read (and so were not checked) under
`inputs_not_checked`, and a suffix with nothing left under
`modalities_not_run`. Functional and diffusion images are not checked.

#### Input NIDM lookup

For a subject (and session, under `--session-label`) the app uses the first
of these that exists in the NIDM input directory (`--nidm-input-dir`, default
`<bids_dir>/../NIDM`):

1. `sub-{id}/ses-{label}/nidm.ttl`
2. `sub-{id}/ses-{label}/sub-{id}_ses-{label}.ttl`
3. `sub-{id}/nidm.ttl`
4. any `*.ttl` in `sub-{id}/`
5. `nidm.ttl` (dataset-level file)

Input NIDM must be Turtle. When `sub-{id}/` has no `*.ttl` but has a
`*.jsonld` or `*.json-ld` file, step 4 picks that file and the job fails with
an error naming it, instead of reading it.

A `--nidm-input-dir` given on the command line must be an existing, non-empty
directory the app can search. Otherwise the app exits with a usage error
(status 2) before it creates the output directory or starts MRIQC. An empty
directory is usually a datalad subdataset that was never installed
(`datalad get -n <path>` installs it; annexed NIDM files then still need
`datalad get`) or an empty mount. When the option is given more than once,
the last value is the one used and checked. Without the option, a
missing `<bids_dir>/../NIDM` is not an error, and neither is a directory that
holds no file for the subject: the app then writes `nidm.ttl` without an input
document. When the NIDM input directory exists (given or default) but has no
file for the job's subject or session, the log has a WARNING before the
conversion that names the subject, the session and the reason (no directory
for the subject, no file for the session, or a per-session input on a run
without `--session-label`). The warning does not fail the job.

A git-annex file whose content is not here counts as a file that exists: a
broken symbolic link (a locked file whose content was never fetched) or a small
pointer file starting with `/annex/objects/` (an unlocked one). When the file
the lookup would use is one, the subject fails before MRIQC runs, with an error
naming the file and suggesting `datalad get <path>`, and no `nidm.ttl` is
written for it; the app exits 1. For a broken link the error also gives the
link's target, since a link also breaks when its target is outside what the
container can see: git-annex links are relative and point into the dataset's
`.git/annex`, so bind the dataset root, not only its NIDM directory. The
lookup does not skip a file it would use because its content is missing,
since a readable later candidate may be a different record: a broken
`ses-{label}/nidm.ttl` fails the subject even when
`ses-{label}/sub-{id}_ses-{label}.ttl`, a file in `sub-{id}/` or the
dataset-level `nidm.ttl` is readable. A file the lookup would not reach is not
an error, for example a broken dataset-level `nidm.ttl` when the subject has a
readable file of its own. A subject whose lookup fails for another reason (an
unreadable directory, say) also fails before MRIQC; the other subjects of the
run go on. A missing NIDM directory, or one with no file for the subject, still
gives a standalone `nidm.ttl` as above. With `--skip-nidm-conversion` the input
NIDM is not read and an unfetched file does not fail the job.

#### How IQM records are written

All IQM JSONs of a job go to csv2nidm as one multi-row CSV, which it writes
into a new graph. When there is an input NIDM, the app attaches that graph to
it: each IQM record's derivative activity gets `prov:used` pointing at the
acquisition whose image has the record's `bids_name` as its BIDS name, and is
associated with the input's participant and project.

Without an input NIDM, `nidm.ttl` is that new graph with one Person for the
subject and one `nidm:Session`, which is part of the Project and which every
IQM record's derivative activity is part of. PyNIDM's
`GetParticipantUUIDsForProject` finds a project's participants through its
Sessions. The Session has no label, also under `--session-label`; the session
label is on each IQM record (`bids:session_number`).

Under `--session-label`, only IQM JSONs whose filename carries that session
(`ses-{label}`) are written. A `--mriqc-output-dir` holding several sessions
of a subject therefore still gives each session's `nidm.ttl` its own records
only; the others are skipped and listed in the log.

csv2nidm's own append mode (`-nidm`) is not used. It matches a derivative to
an acquisition by session/task/run, and bidsmri2nidm records run and task only
for functional images, so in that mode T1w IQMs were either dropped or linked
to a BOLD acquisition with the same run number, with exit status 0.

PyNIDM's own `GetDerivativesDataForSubject` only finds derivatives whose
software agent has `rdf:type prov:SoftwareAgent`. csv2nidm (PyNIDM 4.5.0) never
gives the MRIQC agent that type, so the query found no MRIQC data in the result.
csv2nidm also gives the IQM records and the agent their NIDM types through
`rdfs:type`, a predicate neither RDF nor RDFS defines. Before writing
`nidm.ttl`, the app rewrites those triples as `rdf:type` and adds
`prov:SoftwareAgent` to the agent. Output from a csv2nidm that already types the
agent `prov:SoftwareAgent` (incf-nidash/PyNIDM#457) is not rewritten. csv2nidm
from PyNIDM 5.0.0, which the image ships, already writes `rdf:type` and types
the agent `prov:SoftwareAgent`, so with it the rewrite changes nothing.

csv2nidm reads the IQM CSV with pandas and keeps only the subject id as text,
so a label column that looks numeric is read as numbers. When a job has images
with and without a run (T1w next to `run-1` BOLD), run 1 came out as the text
`"1.0"`; a session label `01` came out as `"1"`, and a numeric `acq` label as
`1.0` (`xsd:float`). Before writing `nidm.ttl`, the app sets each IQM record's
labels from the CSV:

- the run as `nidm:AcquisitionObject`, an `xsd:integer` in canonical form
  (`run-01` gives `1`): the type PyNIDM's schema gives the run, and the value
  bidsmri2nidm's run reads back as from its Turtle (rdflib reads
  `"01"^^xsd:integer` as `1`). A pattern such as `nidm:AcquisitionObject 1`,
  or a join on the run, therefore matches the IQM record as it matches the
  input's acquisition. A run label that is not a whole number is kept as text;
- session (`bids:session_number`), task (`nidm:Task`) and the `acq`, `ce` and
  `rec` labels as plain literals with the text of the filename, the form
  bidsmri2nidm 5.0.0 writes for the session number and task, so a SPARQL join
  on the session matches the input's Session. csv2nidm, PyNIDM's documented
  query shapes and input NIDM from bidsmri2nidm 4.5.0 use `xsd:string` for
  these instead, and rdflib does not treat `"rest"` and `"rest"^^xsd:string`
  as equal; a query meant to match either form should compare with `str()`,
  e.g. `FILTER(str(?task) = "rest")`.

An empty label, and the `None` task of anatomical images, gets no triple. If
csv2nidm's records and the CSV rows do not correspond one to one (by the IQM
JSON path), the job fails rather than writing labels it could not check.

A job fails (non-zero exit), and writes no `nidm.ttl`, when csv2nidm fails,
when an IQM record matches no acquisition or several, or when the result does
not hold exactly one IQM record per IQM JSON. Records are matched to IQM JSONs,
and to the input's acquisitions, by `bids_name`, not by `prov:Location` (a path
in the job's workspace); records without a `bids_name`, from files written
before the column existed, are not counted. An IQM JSON the app cannot read
also fails the job, but the records of the others are still written. When the
app runs MRIQC itself, the job also fails when MRIQC exits
non-zero or no IQM JSON is found for a subject, unless the rerun without an
[image it cannot rate](#anatomical-images-mriqc-cannot-rate) succeeds. Such a
subject is not converted to NIDM, even if MRIQC wrote some IQM JSONs before
failing.

This catches MRIQC failures, not every missing IQM:
- MRIQC itself skips runs it cannot process (BOLD runs under 5 volumes, DWI
  under 7, anatomical images with more than one volume), logs a warning and
  exits 0, so those runs have no IQMs and the job still succeeds. If every
  run of a modality is dropped, MRIQC 25 crashes instead, and the job fails.
- With `--skip-mriqc` or `--mriqc-output-dir` there is no MRIQC exit status to
  check, and the app converts the IQM JSONs it finds.

#### Re-running into an existing output directory

Just before it starts MRIQC, the app removes what an earlier run left for the
same subject, or for the same session under `--session-label`, and logs each
path: `nidm.ttl`, MRIQC's results directory (`mriqc/sub-{id}/[ses-{label}/]`)
and its HTML reports. The new `nidm.ttl` therefore holds only IQMs of this run,
and an MRIQC run that fails leaves no earlier `nidm.ttl` beside it. **To keep
earlier results, write to another output directory.**

- MRIQC's `logs/` and the outputs of other subjects and sessions are left.
- An `nidm.ttl` that is among the files the app looks for as input NIDM is
  left: that is the case when the NIDM input directory is the output directory.
- With `--skip-nidm-conversion` the earlier `nidm.ttl` is removed too, and none
  is written: it would describe IQMs that are no longer there.
- None of these are removed with `--skip-mriqc`, `--mriqc-output-dir`, or
  MRIQC's `--reports-only` or `--dry-run`, or for a subject that fails before
  MRIQC starts (for example because its input NIDM is not available). When the
  app goes on to the NIDM conversion, it then converts the IQM JSONs that are
  there, from whichever run.
- If something cannot be removed, or is behind a symbolic link that leads out
  of the subject's output directory, that subject fails and MRIQC is not run
  for it.

#### Diffusion (dwi) images

dwi IQMs are not converted to NIDM yet. The MRIQC IQM data dictionary the
conversion uses has no dwi metrics, and csv2nidm, given a column the
dictionary does not describe, asks for an annotation on standard input, which
fails in a batch job without writing `nidm.ttl`. So:

- Naming `dwi` in MRIQC's `-m`/`--modalities` in a run that starts MRIQC
  and converts to NIDM is a usage error (status 2), before MRIQC starts. The
  app passes MRIQC a single `-m`: `-m`, `--modalities` and every long prefix
  of it from `--mo` on, with or without `=`, are one option, and when it is
  given more than once the last one counts. The attached short forms
  `-mdwi` and `-m=dwi` are read as `-m dwi`, as MRIQC reads them.
  Drop `dwi` (`-m T1w T2w bold`), or add `--skip-nidm-conversion` to rate dwi
  without NIDM conversion. With `--skip-mriqc` or `--mriqc-output-dir` MRIQC
  does not run, `-m` has no effect, and it is not checked.
- Without `-m`, MRIQC rates every modality, dwi included, and writes its dwi
  IQMs and reports under `mriqc/` as usual. The NIDM conversion leaves the dwi
  IQM JSONs out, logs one warning that lists them, and converts the others.
  The left-out files are also listed, relative to the MRIQC output directory,
  under `dwi_iqms_not_converted` in the subject's `processing_summary.json`.
  A summary that cannot be read (for example one cut short by a killed job)
  is replaced, with `earlier_summary_unreadable` giving the reason; without
  dwi IQMs it is left as it is. Either way the app logs a warning.
  A failure in MRIQC's dwi workflow still fails the subject, like any other
  MRIQC failure; pass `-m T1w T2w bold` to avoid running it.
- dwi IQM JSONs found in `--mriqc-output-dir`, or left by an earlier run, are
  left out the same way.
- A subject whose only IQM JSONs are dwi gets no `nidm.ttl`, and the job
  fails.

An IQM JSON counts as dwi when it is in a `dwi/` directory or its BIDS suffix
is `dwi` (`sub-01_ses-1_run-1_dwi.json`).

**Running under BABS:** pair this layout with `zip_foldernames: {${subid}: "<version>"}`
so the zip's top-level folder is `sub-{id}` and results unzip straight into
`<derivative_name>/sub-{id}/...`.

### Examples

**Process single subject:**
```bash
mriqc-nidm /data/bids /data/output participant \
  --participant-label 001 \
  --nidm-input-dir /data/NIDM
```

**Process subject with specific session:**
```bash
mriqc-nidm /data/bids /data/output participant \
  --participant-label 001 \
  --session-label baseline \
  --nidm-input-dir /data/NIDM
```

**Use existing MRIQC outputs:**
```bash
mriqc-nidm /data/bids /data/output participant \
  --participant-label 001 \
  --nidm-input-dir /data/NIDM \
  --skip-mriqc \
  --mriqc-output-dir /data/existing_mriqc
```

**Run MRIQC only (skip NIDM conversion):**
```bash
mriqc-nidm /data/bids /data/output participant \
  --participant-label 001 \
  --skip-nidm-conversion
```

## Development

Install in development mode:
```bash
pip install -e .
```

Run tests:
```bash
pytest tests/ -v
```

## Citation

If you use this tool, please cite:
- MRIQC: https://doi.org/10.1371/journal.pone.0184661
- NIDM: http://nidm.nidash.org/

## Part of SIMPLE2

This app is one of three NIDM BIDS Apps run over the SIMPLE2 study datasets (ABIDE, ABIDE II and ADHD-200), together with [ants-nidm_bidsapp](https://github.com/ReproNim/ants-nidm_bidsapp) and [freesurfer-nidm_bidsapp](https://github.com/ReproNim/freesurfer-nidm_bidsapp). Each app reads a subject's existing NIDM record and adds its own results to it. Those input records are built by [simple2_bids2nidm](https://github.com/sensein/simple2_bids2nidm), and the input records and the PyNIDM in the app's image must share a PyNIDM major version. To run the app over many subjects on a SLURM cluster, use [simple2_bidsapp_babs](https://github.com/ReproNim/simple2_bidsapp_babs), which holds the BABS wrappers for all three apps. Its README section [The SIMPLE2 repositories](https://github.com/ReproNim/simple2_bidsapp_babs#the-simple2-repositories) describes how the repositories fit together and how the wrappers check the PyNIDM version.

## License

MIT License - See [LICENSE](LICENSE) file for details.

## Links

- Repository: https://github.com/ReproNim/mriqc-nidm_bidsapp
- Issues: https://github.com/ReproNim/mriqc-nidm_bidsapp/issues
