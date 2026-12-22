#!/usr/bin/env python
"""
Attach MRIQC IQM records to an existing NIDM graph.

csv2nidm can append derivative data to an existing NIDM file itself (its
-nidm mode), but it links each derivative to an acquisition by matching the
CSV's session/task/run against the acquisition metadata. bidsmri2nidm
records run and task only on functional images, so in that mode csv2nidm
drops T1w IQM rows that have no run and links T1w rows that do have one to
the BOLD acquisition with the same run number. Both happen with exit
status 0.

The app therefore lets csv2nidm write all IQM records of a job into a new
graph (where it keeps every row) and attaches that graph to the input NIDM
here, linking each IQM record to the acquisition whose image has the BIDS
name the record carries in its bids_name column. An IQM record that matches
no acquisition, or more than one, is an error rather than a guess.
"""

import csv
import logging
import uuid
from collections import Counter
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from rdflib import RDF, RDFS, Graph, Literal, Namespace, URIRef
from rdflib.util import guess_format

from .json_to_csv import BIDS_NAME_COLUMN, IMAGE_ENTITIES, extract_bids_name

PROV = Namespace("http://www.w3.org/ns/prov#")
NIDM = Namespace("http://purl.org/nidash/nidm#")
DCT = Namespace("http://purl.org/dc/terms/")
NIIRI = Namespace("http://iri.nidash.org/")
SIO = Namespace("http://semanticscience.org/ontology/sio.owl#")
BIDS = Namespace("http://bids.neuroimaging.io/")
NDAR = Namespace("https://ndar.nih.gov/api/datadictionary/v2/dataelement/")
# The IQM properties' namespace (json_to_csv's software url). csv2nidm 4.x
# binds the prefix mriqc to it. csv2nidm 5.0.0 builds its output with
# rdflib's Graph.__add__, which binds the prefixes of both operands by
# iterating a set: the project graph it parsed back names this namespace ns1,
# its CDE graph names it mriqc, and whichever the process's string hash seed
# puts last wins, so the same input gives ns1: or mriqc: from run to run.
# Every graph the app writes goes through serialize_nidm, which binds mriqc.
MRIQC = Namespace("https://mriqc.readthedocs.io/en/stable/")
# Bound by bidsmri2nidm as dcmitype; rdflib combines graphs' bindings from a
# set, so csv2nidm's output and the merge named it dcmitype or dctypes
# depending on the string hash seed.
DCMITYPE = Namespace("http://purl.org/dc/dcmitype/")
# csv2nidm writes rdfs:type (not a term of the closed RDFS namespace) on the
# entities of a new file.
RDFS_TYPE = URIRef(str(RDFS) + "type")
NFO_FILENAME = URIRef(
    "http://www.semanticdesktop.org/ontologies/2007/03/22/nfo#filename"
)

_IMAGE_SUFFIXES = (".nii.gz", ".nii", ".json")


class IQMLinkError(RuntimeError):
    """An IQM record could not be tied to exactly one input acquisition."""


def _image_stem(name: str) -> str:
    """BIDS name of an image or IQM file without directory or extension."""
    name = name.rsplit("/", 1)[-1]
    for suffix in _IMAGE_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _iqm_records(graph: Graph) -> Dict[URIRef, Tuple[str, Optional[str]]]:
    """Map each IQM DerivativeCollection entity to its location and BIDS name.

    The location is prov:Location, which csv2nidm sets from the source_url
    column (the IQM JSON path). The BIDS name is the value of the data
    element csv2nidm mints for the bids_name column, found by its
    nidm:sourceVariable; it is None for a record without one, such as a
    record written before the column existed.

    csv2nidm types the entity with rdfs:type when it writes a new file and
    with rdf:type when it appends, so both are accepted.
    """
    name_predicates = [
        element
        for element, variable in graph.subject_objects(NIDM.sourceVariable)
        if str(variable) == BIDS_NAME_COLUMN
    ]
    records = {}
    for ent, loc in graph.subject_objects(PROV.Location):
        if not str(loc).endswith(".json"):
            continue
        typed = (ent, RDF.type, NIDM.DerivativeCollection) in graph or (
            ent, RDFS_TYPE, NIDM.DerivativeCollection
        ) in graph
        if typed:
            names = {str(n) for p in name_predicates for n in graph.objects(ent, p)}
            records[ent] = (str(loc), names.pop() if len(names) == 1 else None)
    return records


def fix_csv2nidm_types(ttl: Path) -> int:
    """
    Type csv2nidm's IQM records and software agent with rdf:type, in place.

    PyNIDM's GetDerivativesDataForSubject only follows derivative activities
    whose agent has rdf:type prov:SoftwareAgent. csv2nidm (PyNIDM 4.5.0, and
    upstream at the time of writing) never gives the MRIQC agent that type
    (only its own export-provenance agents get it): with -out it
    gives the MRIQC agent and the IQM DerivativeCollection entities their
    NIDM types through rdfs:type, a predicate neither RDF nor RDFS defines,
    and with -nidm it types the agent rdf:type nidm:SoftwareAgent only.
    Either way the query returns no MRIQC data. Every rdfs:type triple
    becomes rdf:type, and each nidm:SoftwareAgent also gets
    prov:SoftwareAgent. A graph whose agents already have prov:SoftwareAgent
    and that has no rdfs:type is not rewritten.

    Args:
        ttl: Turtle file written by csv2nidm; rewritten when anything changes

    Returns:
        Number of triples added
    """
    graph = Graph()
    graph.parse(ttl, format="turtle")
    before = len(graph)
    added = 0
    for s, o in list(graph.subject_objects(RDFS_TYPE)):
        graph.remove((s, RDFS_TYPE, o))
        if (s, RDF.type, o) not in graph:
            graph.add((s, RDF.type, o))
            added += 1
    for agent in list(graph.subjects(RDF.type, NIDM.SoftwareAgent)):
        if (agent, RDF.type, PROV.SoftwareAgent) not in graph:
            graph.add((agent, RDF.type, PROV.SoftwareAgent))
            added += 1
    if added or len(graph) != before:
        graph.serialize(destination=str(ttl), format="turtle")
    return added


def _run_literal(label: str) -> Literal:
    """The run as an xsd:integer in canonical form ("01" -> 1), or the label
    as a plain literal when it is not a whole number (a malformed filename
    must not fail the job)."""
    try:
        return Literal(int(label))
    except ValueError:
        return Literal(label)


class IQMLabelError(RuntimeError):
    """csv2nidm's IQM records and the IQM CSV rows do not correspond."""


def restore_bids_labels(iqm_ttl: Path, iqm_csv: Path) -> int:
    """
    Record each IQM record's BIDS labels as the IQM CSV holds them, in place.

    csv2nidm re-reads the CSV with pandas and keeps only the subject id
    column as text, so pandas reads any other label column that looks
    numeric as numbers. A run column that mixes images without a run
    (T1w) and images with one becomes float, and csv2nidm writes run 1 as
    the text "1.0"; a session label 01 becomes "1"; a numeric acq, ce or rec
    label becomes xsd:float 1.0, or xsd:integer 1 when no cell is empty.

    Each record is matched to its CSV row by prov:Location, which csv2nidm
    sets from the row's source_url, and gets:

    - run as nidm:AcquisitionObject, an xsd:integer in canonical form (run-01
      gives 1): the type PyNIDM's schema gives run, and the value rdflib reads
      bidsmri2nidm's run as ("01"^^xsd:integer parses to 1). A pattern such
      as ``nidm:AcquisitionObject 1``, or a join on run, then matches the
      record as it matches the acquisition; in rdflib an xsd:int would not.
    - ses as bids:session_number, task as nidm:Task, and acq, ce and rec under
      their data-element property, as plain literals with the label text
      unchanged: the form bidsmri2nidm 5.0.0 writes for the session number
      and task, so a join on the value matches. csv2nidm writes xsd:string,
      which rdflib does not treat as equal; compare with str() to match both.

    An empty label, and the "None" task of anatomical images, gets no triple,
    as csv2nidm does.

    Args:
        iqm_ttl: Turtle file written by csv2nidm; rewritten when anything changes
        iqm_csv: The CSV csv2nidm converted (combine_iqm_csvs)

    Returns:
        Number of records changed

    Raises:
        IQMLabelError: If an IQM record has no CSV row or a CSV row has no
            record, e.g. because csv2nidm wrote prov:Location differently.
            The file is not rewritten in that case.
    """
    with open(iqm_csv, newline="") as f:
        rows = {row.get("source_url"): row for row in csv.DictReader(f)}

    graph = Graph()
    graph.parse(iqm_ttl, format="turtle")
    records = {ent: loc for ent, (loc, _) in _iqm_records(graph).items()}

    unmatched_records = sorted(set(records.values()) - set(rows))
    unmatched_rows = sorted(str(url) for url in set(rows) - set(records.values()))
    if unmatched_records or unmatched_rows:
        raise IQMLabelError(
            f"csv2nidm's IQM records in {iqm_ttl.name} do not match the rows of "
            f"{iqm_csv.name} by source_url: records without a row: "
            f"{unmatched_records or 'none'}; rows without a record: "
            f"{unmatched_rows or 'none'}"
        )

    entity_properties = {
        entity: [
            cde for cde, name in graph.subject_objects(NIDM.sourceVariable)
            if str(name) == entity
        ]
        for entity in IMAGE_ENTITIES
    }

    changed = 0
    for record, location in records.items():
        row = rows[location]
        task = row.get("task", "")
        wanted = [
            (NIDM.AcquisitionObject,
             _run_literal(row["run"]) if row.get("run") else None),
            (BIDS.session_number, Literal(row["ses"]) if row.get("ses") else None),
            (NIDM.Task, Literal(task) if task not in ("", "None") else None),
        ]
        for entity in IMAGE_ENTITIES:
            label = row.get(entity, "")
            for prop in entity_properties[entity]:
                wanted.append((prop, Literal(label) if label else None))

        record_changed = False
        for prop, literal in wanted:
            current = set(graph.objects(record, prop))
            target = {literal} if literal is not None else set()
            if current != target:
                graph.remove((record, prop, None))
                if literal is not None:
                    graph.add((record, prop, literal))
                record_changed = True
        changed += record_changed

    if changed:
        graph.serialize(destination=str(iqm_ttl), format="turtle")
    return changed


def serialize_nidm(graph: Graph, destination: Path) -> None:
    """Write graph to destination as Turtle, the IQM properties' namespace
    named mriqc and the DCMI types namespace dcmitype, whatever prefixes the
    graph had bound to them: rdflib picks between two prefixes for one
    namespace by the string hash seed, so the same run would otherwise write
    different text."""
    graph.bind("mriqc", MRIQC, override=True, replace=True)
    graph.bind("dcmitype", DCMITYPE, override=True, replace=True)
    graph.serialize(destination=str(destination), format="turtle")


def merge_subject_persons(graph: Graph) -> int:
    """
    Reduce the Persons that share one ndar:src_subject_id to a single Person.

    csv2nidm mints a prov:Person for every CSV row, so a subject with N IQM
    records has N Persons with the same subject id, each tied to its own
    record by a sio:Subject association. A lookup that starts from the
    subject's Person, such as PyNIDM's GetDerivativesDataForSubject, then
    found one record of N. With one Person it finds all of them.

    The Person with the smallest IRI is kept; every triple that pointed at
    another one is re-pointed to it, as merge_iqms_into_nidm does for the
    input participant, and the others are removed with all their own
    properties (the kept Person keeps its own).

    Persons without a subject id, and Persons with more than one, are left
    alone.

    Args:
        graph: csv2nidm's IQM graph; changed in place

    Returns:
        Number of Persons removed
    """
    by_id: Dict[str, List[URIRef]] = {}
    people = {
        person
        for rdf_type in (RDF.type, RDFS_TYPE)
        for person in graph.subjects(rdf_type, PROV.Person)
    }
    for person in sorted(people):
        ids = {str(i) for i in graph.objects(person, NDAR.src_subject_id)}
        if len(ids) == 1:
            by_id.setdefault(ids.pop(), []).append(person)

    removed = 0
    for persons in by_id.values():
        keep, *others = sorted(persons)
        for person in others:
            for s, p in list(graph.subject_predicates(person)):
                graph.remove((s, p, person))
                graph.add((s, p, keep))
            graph.remove((person, None, None))
            removed += 1
    return removed


def add_session(graph: Graph) -> int:
    """
    Put the IQM records' activities in a nidm:Session of their project.

    csv2nidm makes each derivative activity part of the Project itself and
    writes no Session. PyNIDM's GetParticipantUUIDsForProject goes from the
    project to its Sessions, to their activities, to the subject, so it listed
    nobody. The Session has no label, as in the NIDM that fs_to_nidm writes
    without an input; each IQM record carries its own session label.

    Only activities with a subject are moved. The Session's IRI is derived from
    the project's, so that one graph always gives the same output.

    Args:
        graph: csv2nidm's IQM graph; changed in place

    Returns:
        Number of activities moved into a Session
    """
    moved = 0
    for project in sorted(set(graph.subjects(RDF.type, NIDM.Project))):
        activities = [
            activity for activity in graph.subjects(DCT.isPartOf, project)
            if _participant(graph, activity) is not None
        ]
        if not activities:
            continue
        session = NIIRI[str(uuid.uuid5(uuid.NAMESPACE_URL, f"{project}#session"))]
        graph.add((session, RDF.type, PROV.Activity))
        graph.add((session, RDF.type, NIDM.Session))
        graph.add((session, DCT.isPartOf, project))
        for activity in activities:
            graph.remove((activity, DCT.isPartOf, project))
            graph.add((activity, DCT.isPartOf, session))
        moved += len(activities)
    return moved


def write_iqm_nidm(iqm_ttl: Path, output_ttl: Path) -> None:
    """Write csv2nidm's IQM graph to output_ttl as the subject's NIDM (the
    case without an input NIDM), through serialize_nidm, with one Person per
    subject id instead of one per IQM record, and with the records'
    activities in a nidm:Session."""
    graph = Graph()
    graph.parse(iqm_ttl, format="turtle")
    merge_subject_persons(graph)
    add_session(graph)
    serialize_nidm(graph, output_ttl)


def _participant(graph: Graph, activity) -> Optional[URIRef]:
    """Agent associated with an activity in the sio:Subject role."""
    for assoc in graph.objects(activity, PROV.qualifiedAssociation):
        if graph.value(assoc, PROV.hadRole) == SIO.Subject:
            return graph.value(assoc, PROV.agent)
    return None


def merge_iqms_into_nidm(
    input_ttl: Path,
    iqm_ttl: Path,
    output_ttl: Path,
    logger: Optional[logging.Logger] = None,
    source: Optional[Path] = None,
) -> int:
    """
    Attach the IQM records in iqm_ttl to the NIDM graph in input_ttl.

    For each IQM record, the acquisition object in input_ttl whose
    nfo:filename has the record's bids_name as its BIDS name is located; the
    derivative activity then gets prov:used to that acquisition activity,
    becomes part of the input project, and is associated with the input's
    participant. The Project, Collection and per-row Person nodes that
    csv2nidm mints for a new file are dropped so the subject is not
    duplicated.

    Args:
        input_ttl: Existing NIDM graph (e.g. from bidsmri2nidm)
        iqm_ttl: Graph written by `csv2nidm -derivative` without -nidm
        output_ttl: Where to write the merged graph (may equal input_ttl)
        logger: Optional logger instance
        source: The input NIDM as found in the NIDM input directory, named in
            errors when input_ttl is a working copy of it (default input_ttl)

    Returns:
        Number of IQM records linked

    Raises:
        IQMLinkError: If any IQM record has no bids_name, or matches zero or
            several acquisitions. Nothing is written in that case.
    """
    if logger is None:
        logger = logging.getLogger(__name__)

    source = source or input_ttl
    base = Graph()
    # Parsed by extension. The app passes the input NIDM it found, read only,
    # and refuses a non-Turtle input before getting here, so in the app this
    # is Turtle.
    base.parse(input_ttl, format=guess_format(str(input_ttl)) or "turtle")
    iqm = Graph()
    iqm.parse(iqm_ttl, format="turtle")

    acquisitions: Dict[str, List[URIRef]] = {}
    for obj, filename in base.subject_objects(NFO_FILENAME):
        if (obj, RDF.type, NIDM.AcquisitionObject) in base:
            acquisitions.setdefault(_image_stem(str(filename)), []).append(obj)

    scaffold_projects = set(iqm.subjects(RDF.type, NIDM.Project))
    scaffold_persons = set(iqm.subjects(RDF.type, PROV.Person))
    scaffold_collections = set(iqm.subjects(RDF.type, PROV.Collection))

    records = _iqm_records(iqm)
    unnamed = sorted(loc for loc, name in records.values() if name is None)
    if unnamed:
        # csv2nidm did not write the column; the record cannot name its image.
        raise IQMLinkError(
            f"MRIQC IQM records without a {BIDS_NAME_COLUMN} in {iqm_ttl}: "
            + "; ".join(unnamed)
        )

    problems = []
    input_project = None
    for ent, (_, stem) in sorted(records.items(), key=lambda kv: kv[1]):
        matches = acquisitions.get(stem, [])
        if len(matches) != 1:
            problems.append(
                f"{stem}: {len(matches)} acquisitions have this image name"
            )
            continue
        acq_activity = base.value(matches[0], PROV.wasGeneratedBy)
        session = base.value(acq_activity, DCT.isPartOf)
        project = base.value(session, DCT.isPartOf) if session else None
        participant = _participant(base, acq_activity)
        if acq_activity is None or project is None or participant is None:
            problems.append(
                f"{stem}: the acquisition lacks its activity, "
                f"session/project or participant"
            )
            continue
        input_project = input_project or project

        for activity in iqm.objects(ent, PROV.wasGeneratedBy):
            iqm.add((activity, PROV.used, acq_activity))
            for old in scaffold_projects:
                if (activity, DCT.isPartOf, old) in iqm:
                    iqm.remove((activity, DCT.isPartOf, old))
                    iqm.add((activity, DCT.isPartOf, project))
            for assoc in iqm.objects(activity, PROV.qualifiedAssociation):
                if iqm.value(assoc, PROV.hadRole) == SIO.Subject:
                    iqm.set((assoc, PROV.agent, participant))
        logger.debug(f"Linked IQM record {stem} to {acq_activity}")

    if problems:
        raise IQMLinkError(
            f"Cannot link MRIQC IQM records to the input NIDM {source}: "
            + "; ".join(problems)
            + ". The input NIDM must describe the images MRIQC rated: it has "
            "to come from this BIDS dataset. Regenerate it from this dataset "
            "with bidsmri2nidm."
        )

    # Anything else that pointed at csv2nidm's own project (its export
    # provenance record) now points at the input project.
    for old in scaffold_projects:
        for s, p in list(iqm.subject_predicates(old)):
            iqm.remove((s, p, old))
            if input_project is not None:
                iqm.add((s, p, input_project))
    for node in scaffold_projects | scaffold_persons | scaffold_collections:
        iqm.remove((node, None, None))
        iqm.remove((None, None, node))

    merged = base + iqm
    for graph in (base, iqm):
        for prefix, namespace in graph.namespaces():
            merged.bind(prefix, namespace, override=False)
    serialize_nidm(merged, output_ttl)

    logger.info(
        f"Linked {len(records)} MRIQC IQM record(s) to input acquisitions "
        f"in {output_ttl.name}"
    )
    return len(records)


def check_iqm_records(nidm_ttl: Path, json_files: Iterable[Path]) -> List[str]:
    """
    Check that nidm_ttl holds exactly one IQM record per IQM JSON.

    Records are matched on their bids_name, the BIDS name of the image the
    IQM JSON rates (its filename without ".json"), not on prov:Location: the
    location is a path in the job's workspace, while the name is what tells
    apart images such as the echoes of one run. Records without a bids_name
    are not counted.

    A record of the same image already in the input NIDM, such as an earlier
    run's output, is counted too, so such an input fails the check rather
    than giving the image two records.

    Args:
        nidm_ttl: NIDM graph written for the job
        json_files: IQM JSON files the job converted

    Returns:
        A list of problems; empty when every JSON has exactly one record
    """
    graph = Graph()
    graph.parse(nidm_ttl, format="turtle")
    records = _iqm_records(graph)
    counts = Counter(name for _, name in records.values() if name is not None)

    problems = []
    for json_file in json_files:
        n = counts.get(extract_bids_name(Path(json_file)), 0)
        if n != 1:
            problems.append(f"{Path(json_file).name}: {n} records in NIDM")
    return problems


__all__ = [
    "IQMLabelError",
    "IQMLinkError",
    "check_iqm_records",
    "fix_csv2nidm_types",
    "merge_iqms_into_nidm",
    "merge_subject_persons",
    "restore_bids_labels",
]
