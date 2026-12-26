"""
PDC end-to-end on responses recorded from real PDC (apps/etl/tests/cassettes/pdc/real). Celery runs in place on the
real database. The asserts check the structure, not the numbers of the real data.
"""

import json
from collections import Counter
from datetime import date, datetime
from unittest.mock import patch

import pytest
import requests
from django.conf import settings

from apps.etl.etl_tasks.pdc import extract_and_transform_historical_pdc_data
from apps.etl.extraction.sources.pdc.extract import HAZARD_TYPE_MAP, PDC_HAZARD_ORDER, PDCExtractionMetaDataType
from apps.etl.models import ExtractionData, HazardType, PyStacLoadData, Transform

Status = ExtractionData.Status
Type = PDCExtractionMetaDataType

# EARTHQUAKE from 2025-01-02 00:00 UTC to just after the 4th hazard of the day. PDC has two records (two creators) for
# each of these earthquakes.
START = date(2025, 1, 2)
END_MS = 1735787437242
CASSETTES = [f"test_real_earthquake_chunk.{part}.yaml" for part in (2, 3)]
# The first two earthquakes of 2026-07-04 (Philippines and Chile): their snapshots have people and assets
POPULATED_START = date(2026, 7, 4)
POPULATED_END_MS = 1783135763054


@pytest.fixture(scope="module")
def vcr_cassette_dir():
    return str(settings.BASE_DIR / "apps/etl/tests/cassettes/pdc/real")


@pytest.fixture
def earthquakes(tasks):
    with patch.dict(HAZARD_TYPE_MAP, {"EARTHQUAKE": HazardType.EARTHQUAKE}, clear=True):
        yield tasks


def rows(type_: Type):
    return ExtractionData.objects.filter(metadata__type=type_).order_by("id")


def items(exposure_list: ExtractionData) -> Counter:
    return Counter(
        PyStacLoadData.objects.filter(transform_id__extraction=exposure_list).values_list("collection_id", flat=True)
    )


@pytest.mark.vcr(*CASSETTES)
def test_real_earthquake_chunk(earthquakes, vcr):
    request = requests.Session.request
    requested = []

    def record(session, method, url, *args, **kwargs):
        if url.startswith("https://sentry.pdc.org/"):
            requested.append(url.removeprefix("https://sentry.pdc.org/hp_srv/services/"))
        return request(session, method, url, *args, **kwargs)

    with patch.object(requests.Session, "request", record):
        extract_and_transform_historical_pdc_data(start_date=START, end_ms=END_MS)

    page = rows(Type.HAZARD).get()
    assert page.status == Status.SUCCESS
    hazards = json.loads(page.resp_data.read())
    assert 0 < len(hazards) < 100
    assert {hazard["type_ID"] for hazard in hazards} == {"EARTHQUAKE"}
    assert {hazard["category_ID"] for hazard in hazards} == {"EVENT"}
    keys = [(int(hazard["create_Date"]), hazard["hazard_ID"]) for hazard in hazards]
    assert keys == sorted(keys)
    # Same as apps/etl/etl_tasks/pdc.py
    start_ms = int(datetime(START.year, START.month, START.day).timestamp() * 1000)
    assert all(start_ms < create_date < END_MS for create_date, _ in keys)

    uuids = [hazard["uuid"] for hazard in hazards]
    polygons, lists = rows(Type.POLYGON), rows(Type.EXPOSURE_LIST)
    assert [row.metadata["polygon"]["hazard_uuid"] for row in polygons] == uuids
    assert [row.metadata["exposure_list"]["hazard_uuid"] for row in lists] == uuids
    assert set(polygons.values_list("status", flat=True)) == {Status.SUCCESS}
    assert set(ExtractionData.objects.values_list("metadata__is_historical", flat=True)) == {True}

    # PDC answers 404 for a hazard without exposure data: the list ends with no data, without a retry, and the hazard
    # is transformed without snapshots
    assert set(lists.values_list("status", flat=True)) == {Status.SUCCESS}
    found = [row for row in lists if row.source_validation_status != ExtractionData.ValidationStatus.NO_DATA]
    for row in lists:
        if row.source_validation_status == ExtractionData.ValidationStatus.NO_DATA:
            assert row.attempt_no == 0
            assert not rows(Type.EXPOSURE_DETAIL).filter(parent=row).exists()
    assert found
    snapshot_ids = {row.pk: json.loads(row.resp_data.read()) for row in found}
    details = rows(Type.EXPOSURE_DETAIL)
    assert details.count() == sum(len(ids) for ids in snapshot_ids.values())
    assert set(details.values_list("status", flat=True)) == {Status.SUCCESS}
    for row in found:
        # A snapshot row per id of the list, in the order of the list (PDC sends the newest first)
        ids = list(details.filter(parent=row).values_list("metadata__exposure_detail__exposure_id", flat=True))
        assert ids == snapshot_ids[row.pk]
        assert [float(i) for i in ids] == sorted((float(i) for i in ids), reverse=True)

    # One transform per hazard, all held until they are pushed
    assert Transform.objects.filter(extraction__in=lists).count() == len(hazards)
    assert set(Transform.objects.values_list("status", flat=True)) == {Transform.Status.SUCCESS}
    load_rows = PyStacLoadData.objects.all()
    assert load_rows.exists()
    assert set(load_rows.values_list("is_historical", "status")) == {(True, PyStacLoadData.Status.PENDING)}
    assert set(load_rows.values_list("collection_id", flat=True)) >= {"pdc-events", "pdc-hazards"}

    # The search, then a polygon and an exposure list for each hazard, then the snapshots of each list
    assert requested[0] == "hazards/t/json/search_hazard"
    assert requested.count("hazards/t/json/search_hazard") == 1
    assert json.loads(vcr.requests[0].body)["order"] == PDC_HAZARD_ORDER
    for hazard in hazards:
        polygon = requested.index(f"mags/1/json/get_mags?hazard_id={hazard['hazard_ID']}")
        exposure_list = requested.index(f"hazard/{hazard['uuid']}/exposure")
        assert polygon < exposure_list
        snapshots = [i for i, path in enumerate(requested) if path.startswith(f"hazard/{hazard['uuid']}/exposure/")]
        assert all(exposure_list < i for i in snapshots)
    assert "Authorization" not in vcr.requests[0].headers
    assert vcr.all_played


@pytest.mark.vcr("test_real_snapshots_with_people_make_impact_items.2.yaml")
def test_real_snapshots_with_people_make_impact_items(earthquakes, vcr):
    extract_and_transform_historical_pdc_data(start_date=POPULATED_START, end_ms=POPULATED_END_MS)

    lists = rows(Type.EXPOSURE_LIST)
    assert lists.exists()
    assert set(ExtractionData.objects.values_list("status", flat=True)) == {Status.SUCCESS}
    for exposure_list in lists:
        snapshots = rows(Type.EXPOSURE_DETAIL).filter(parent=exposure_list)
        changed = snapshots.exclude(source_validation_status=ExtractionData.ValidationStatus.NO_CHANGE)
        assert changed.exists()
        transform = Transform.objects.get(extraction=exposure_list)
        assert transform.status == Transform.Status.SUCCESS
        assert transform.metadata["summary"]["skipped_rows"] == 0
        made = items(exposure_list)
        assert (made["pdc-events"], made["pdc-hazards"]) == (1, 1)
        assert made["pdc-impacts"] > 0
        # Impact ids carry the snapshot timestamp, so each changed snapshot has its own impact items
        impact_ids = PyStacLoadData.objects.filter(
            transform_id__extraction=exposure_list, collection_id="pdc-impacts"
        ).values_list("item_id", flat=True)
        assert len(set(impact_ids)) == made["pdc-impacts"]
    assert set(PyStacLoadData.objects.values_list("is_historical", "status")) == {(True, PyStacLoadData.Status.PENDING)}
    assert vcr.all_played
