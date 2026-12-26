from unittest.mock import patch

import pytest

from apps.etl.extraction.sources.pdc.extract import (
    Pagination,
    PDCExposurelistMetadata,
    PdcExposureMetadata,
    PDCExtractionMetadata,
    PDCExtractionMetaDataType,
    PDCExtractionV2,
    PdcHazardInputMetadata,
)
from apps.etl.models import ExtractionData, PyStacLoadData, Transform
from apps.etl.transform.sources.handler import BaseTransformerHandler
from apps.etl.transform.sources.pdc import PDCTransformHandler

Status = ExtractionData.Status
HAZARD_UUID = "uuid-1"


def _make_fetch(hazard_uuid: str = HAZARD_UUID, status: int = Status.SUCCESS) -> ExtractionData:
    """A hazard page with one exposure list, as made by one cron or historical run"""
    page = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url="https://example.com/search_hazard",
            type=PDCExtractionMetaDataType.HAZARD,
            hazard=PdcHazardInputMetadata(pagination=Pagination(page=1, pagesize=100), restrictions=[]),
        ),
        add_to_queue=False,
    )
    page.mark_as_ended(Status.SUCCESS)
    exposure_list = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url=f"https://example.com/hazard/{hazard_uuid}/exposure",
            type=PDCExtractionMetaDataType.EXPOSURE_LIST,
            exposure_list=PDCExposurelistMetadata(hazard_uuid=hazard_uuid, hazard_id=1, geo_obj_id=None),
        ),
        parent_extraction=page,
        add_to_queue=False,
    )
    exposure_list.mark_as_ended(status)
    return exposure_list


def _add_snapshot(exposure_list: ExtractionData, status: int = Status.SUCCESS) -> ExtractionData:
    snapshot = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url="https://example.com/exposure/1",
            type=PDCExtractionMetaDataType.EXPOSURE_DETAIL,
            exposure_detail=PdcExposureMetadata(exposure_id="1", hazard_uuid=HAZARD_UUID, geojson_id=None),
        ),
        parent_extraction=exposure_list,
        add_to_queue=False,
    )
    if status == Status.SUCCESS:
        snapshot.resp_data = "snapshot.json"
        snapshot.save(update_fields=["resp_data"])
    snapshot.mark_as_ended(status)
    return snapshot


def _make_load_row(exposure_list: ExtractionData, status: int = PyStacLoadData.Status.PENDING) -> PyStacLoadData:
    transform, _ = Transform.objects.get_or_create(extraction=exposure_list, trace_id=exposure_list.trace_id)
    return PyStacLoadData.objects.create(
        transform_id=transform,
        trace_id=exposure_list.trace_id,
        collection_id="pdc-events",
        item_type=PyStacLoadData.ItemType.EVENT,
        status=status,
    )


def _transform(exposure_list: ExtractionData):
    with patch.object(BaseTransformerHandler, "handle_transformation") as mock_transform:
        PDCTransformHandler.task(exposure_list.pk)
    return mock_transform


@pytest.mark.django_db
def test_older_list_transformed_after_newer_one_loads_nothing():
    older = _make_fetch()
    newer = _make_fetch()
    _make_load_row(older)

    mock_transform = _transform(older)

    mock_transform.assert_not_called()
    transform = Transform.objects.get(extraction=older)
    assert transform.status == Transform.Status.SUCCESS
    assert transform.metadata["skipped"]["exposure_list_id"] == newer.pk
    assert not PyStacLoadData.objects.filter(transform_id__extraction=older).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("rerun", ["list", "page"])
def test_retried_older_list_still_loses(rerun):
    older = _make_fetch()
    newer = _make_fetch()
    # A retry or a page re-run moves started_at/ended_at past the newer fetch
    retried = older if rerun == "list" else older.parent
    retried.mark_as_started()
    retried.mark_as_ended(Status.SUCCESS)
    assert retried.ended_at > newer.ended_at

    _transform(older).assert_not_called()


@pytest.mark.django_db
def test_newer_failed_list_does_not_skip():
    older = _make_fetch()
    _make_fetch(status=Status.FAILED)

    _transform(older).assert_called_once()


def _make_newer_list_without_snapshots(case: str) -> ExtractionData:
    newer = _make_fetch(status=Status.FAILED if case == "failed list" else Status.SUCCESS)
    if case == "no data":
        newer.source_validation_status = ExtractionData.ValidationStatus.NO_DATA
        newer.save(update_fields=["source_validation_status"])
    if case == "failed snapshots":
        _add_snapshot(newer, status=Status.FAILED)
    return newer


@pytest.mark.django_db
@pytest.mark.parametrize("case", ["failed list", "no data", "failed snapshots"])
def test_older_list_with_a_snapshot_wins_over_a_newer_one_without(case):
    older = _make_fetch()
    _add_snapshot(older)
    newer = _make_newer_list_without_snapshots(case)

    _transform(older).assert_called_once()
    _transform(newer).assert_not_called()
    assert Transform.objects.get(extraction=newer).metadata["skipped"]["exposure_list_id"] == older.pk


@pytest.mark.django_db
def test_newer_list_wins_once_it_has_a_snapshot():
    older = _make_fetch()
    _add_snapshot(older)
    newer = _make_newer_list_without_snapshots("failed snapshots")
    _add_snapshot(newer)

    _transform(older).assert_not_called()
    _transform(newer).assert_called_once()


@pytest.mark.django_db
def test_newer_list_succeeding_during_the_transform_drops_this_transforms_rows():
    older = _make_fetch()
    other_hazard_pending = _make_load_row(_make_fetch(hazard_uuid="uuid-2"))
    newer_rows = []

    def transform_while_newer_list_succeeds(*_):
        newer_rows.append(_make_load_row(_make_fetch()))
        _make_load_row(older)

    with patch.object(BaseTransformerHandler, "handle_transformation", side_effect=transform_while_newer_list_succeeds):
        PDCTransformHandler.task(older.pk)

    pending = PyStacLoadData.objects.filter(status=PyStacLoadData.Status.PENDING)
    assert set(pending.values_list("pk", flat=True)) == {other_hazard_pending.pk, newer_rows[0].pk}


@pytest.mark.django_db
def test_skip_tolerates_duplicate_transforms():
    older = _make_fetch()
    _make_fetch()
    Transform.objects.create(extraction=older, trace_id=older.trace_id)
    Transform.objects.create(extraction=older, trace_id=older.trace_id)

    _transform(older).assert_not_called()

    assert Transform.objects.filter(extraction=older, status=Transform.Status.SUCCESS).count() == 1


def _make_item_row(exposure_list: ExtractionData, item_id: str = "item-1", is_historical: bool = False, **fields):
    row = _make_load_row(exposure_list)
    PyStacLoadData.objects.filter(pk=row.pk).update(item_id=item_id, is_historical=is_historical, **fields)
    return row.pk


def _transform_into_rows(exposure_list: ExtractionData, **row_fields) -> int:
    """Run the transform with a base handler that writes one load row"""
    new_rows = []

    def write_row(*_):
        new_rows.append(_make_item_row(exposure_list, **row_fields))
        Transform.objects.filter(extraction=exposure_list).update(status=Transform.Status.SUCCESS)

    with patch.object(BaseTransformerHandler, "handle_transformation", side_effect=write_row):
        PDCTransformHandler.task(exposure_list.pk)
    return new_rows[0]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "is_new_held, is_old_held, is_deleted",
    [
        (False, False, True),
        (False, True, True),
        (True, True, True),
        (True, False, False),  # A live row loads before the held one, and its item is missing in STAC until then
    ],
)
def test_transform_deletes_the_older_pending_row_of_the_same_item(is_new_held, is_old_held, is_deleted):
    older, newer = _make_fetch(), _make_fetch()
    old_row = _make_item_row(older, is_historical=is_old_held)

    new_row = _transform_into_rows(newer, is_historical=is_new_held)

    assert set(PyStacLoadData.objects.values_list("pk", flat=True)) == ({new_row} if is_deleted else {old_row, new_row})


@pytest.mark.django_db
def test_transform_keeps_the_rows_it_does_not_replace():
    older, newer = _make_fetch(), _make_fetch()
    kept = {
        _make_item_row(older, item_id="item-2"),
        _make_item_row(older, collection_id="pdc-hazards"),
        _make_item_row(older, status=PyStacLoadData.Status.SUCCESS),
    }

    new_row = _transform_into_rows(newer)

    assert set(PyStacLoadData.objects.values_list("pk", flat=True)) == kept | {new_row}


@pytest.mark.django_db
def test_older_list_that_wins_late_replaces_the_rows_of_the_newer_one():
    older = _make_fetch()
    newer = _make_newer_list_without_snapshots("failed snapshots")
    _make_item_row(newer, is_historical=True)
    _add_snapshot(older)

    new_row = _transform_into_rows(older, is_historical=True)

    assert list(PyStacLoadData.objects.values_list("pk", flat=True)) == [new_row]
