from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from amqp.exceptions import NotFound
from django.utils import timezone
from kombu.exceptions import OperationalError

from apps.etl.extraction.sources.pdc.extract import (
    Pagination,
    PDCExposureBatchTask,
    PDCExposurelistMetadata,
    PdcExposureMetadata,
    PDCExtractionMetadata,
    PDCExtractionMetaDataType,
    PDCExtractionV2,
    PdcHazardInputMetadata,
    PdcPolygonMetadata,
)
from apps.etl.models import ExtractionData, Transform
from apps.etl.tasks import trigger_pending_extraction
from apps.etl.transform.sources.pdc import PDCTransformHandler
from main.celery import CeleryQueue
from main.configs import etl_config

Status = ExtractionData.Status
Type = PDCExtractionMetaDataType


def _make(type_: Type, parent=None, status=Status.SUCCESS, hours_ago: float = 12, is_historical=True, **kwargs):
    row = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(url="https://example.com", type=type_, is_historical=is_historical, **kwargs),
        parent_extraction=parent,
        add_to_queue=False,
    )
    at = timezone.now() - timedelta(hours=hours_ago)
    ExtractionData.objects.filter(pk=row.pk).update(status=status, started_at=at, ended_at=at)
    row.refresh_from_db()
    return row


def _make_hazard(is_historical=True, n_details=1, status=Status.SUCCESS):
    """page -> polygon, exposure list -> snapshots, all extracted 12 hours ago"""
    page = _make(
        Type.HAZARD,
        is_historical=is_historical,
        hazard=PdcHazardInputMetadata(pagination=Pagination(page=1, pagesize=100), restrictions=[]),
    )
    polygon = _make(
        Type.POLYGON,
        parent=page,
        is_historical=is_historical,
        polygon=PdcPolygonMetadata(hazard_uuid="uuid-1", hazard_id=1, exposure_obj_id=None),
    )
    exposure_list = _make(
        Type.EXPOSURE_LIST,
        parent=page,
        is_historical=is_historical,
        exposure_list=PDCExposurelistMetadata(hazard_uuid="uuid-1", hazard_id=1, geo_obj_id=polygon.pk),
    )
    polygon.metadata["polygon"]["exposure_obj_id"] = exposure_list.pk
    polygon.save(update_fields=["metadata"])
    details = [
        _make(
            Type.EXPOSURE_DETAIL,
            parent=exposure_list,
            status=status,
            is_historical=is_historical,
            exposure_detail=PdcExposureMetadata(exposure_id=str(i), hazard_uuid="uuid-1"),
        )
        for i in range(n_details)
    ]
    return page, polygon, exposure_list, details


def _make_transform(exposure_list: ExtractionData, hours_ago: float = 6) -> Transform:
    transform = Transform.objects.create(extraction=exposure_list, trace_id=exposure_list.trace_id)
    Transform.objects.filter(pk=transform.pk).update(started_at=timezone.now() - timedelta(hours=hours_ago))
    return transform


def _sweep(queue_message_count: int = 0):
    """Returns the ids of the retriggered extractions and of the transformed exposure lists"""
    with (
        patch("apps.etl.tasks.get_queue_message_count", return_value=queue_message_count),
        patch.object(PDCExtractionV2.task, "apply_async") as mock_extract,
        patch.object(PDCTransformHandler.task, "apply_async") as mock_transform,
    ):
        trigger_pending_extraction()
    for mock, queue in [
        (mock_extract, CeleryQueue.PDC_HISTORICAL_EXTRACTION),
        (mock_transform, CeleryQueue.PDC_HISTORICAL_TRANSFORM),
    ]:
        assert {call.kwargs["queue"] for call in mock.call_args_list} <= {queue}
    return (
        [call.kwargs["args"][0] for call in mock_extract.call_args_list],
        [call.args[0][0] for call in mock_transform.call_args_list],
    )


@pytest.mark.django_db
def test_failed_historical_snapshot_requeues_its_list():
    _, _, exposure_list, (detail,) = _make_hazard(status=Status.FAILED)
    _make_transform(exposure_list)

    assert _sweep() == ([exposure_list.pk], [])
    detail.refresh_from_db()
    assert detail.metadata["auto_retrigger_count"] == 1


@pytest.mark.django_db
def test_cron_rows_are_not_swept():
    page, _, exposure_list, _ = _make_hazard(is_historical=False, status=Status.FAILED)
    ExtractionData.objects.filter(pk=page.pk).update(status=Status.FAILED)
    # Rows created before the flag existed
    ExtractionData.objects.update(metadata={"type": Type.EXPOSURE_DETAIL})

    assert _sweep() == ([], [])


@pytest.mark.django_db
def test_row_is_left_alone_after_three_auto_retriggers():
    _, _, exposure_list, _ = _make_hazard(status=Status.FAILED)
    _make_transform(exposure_list)

    assert [_sweep() for _ in range(4)] == [([exposure_list.pk], [])] * 3 + [([], [])]


@pytest.mark.django_db
@pytest.mark.parametrize("status", [Status.ON_RETRY, Status.IN_PROGRESS])
@pytest.mark.parametrize("hours_ago, is_swept", [(1, False), (7, True)])
def test_stuck_rows_wait_six_hours(status, hours_ago, is_swept):
    _, _, exposure_list, _ = _make_hazard()
    _make_transform(exposure_list)
    stuck = _make(
        Type.EXPOSURE_LIST,
        status=status,
        hours_ago=hours_ago,
        exposure_list=PDCExposurelistMetadata(hazard_uuid="uuid-2", hazard_id=2, geo_obj_id=None),
    )

    assert _sweep()[0] == ([stuck.pk] if is_swept else [])


@pytest.mark.django_db
def test_each_exposure_list_is_queued_once():
    _, _, exposure_list, _ = _make_hazard(n_details=3, status=Status.FAILED)
    ExtractionData.objects.filter(pk=exposure_list.pk).update(status=Status.FAILED)
    _make_transform(exposure_list)

    assert _sweep() == ([exposure_list.pk], [])


@pytest.mark.django_db
def test_pages_go_alone():
    page, _, exposure_list, _ = _make_hazard()
    _make_transform(exposure_list)
    other_page, _, other_list, _ = _make_hazard()
    _make_transform(other_list)
    ExtractionData.objects.filter(pk__in=[page.pk, other_list.pk]).update(status=Status.FAILED)

    assert _sweep()[0] == [page.pk]


@pytest.mark.django_db
def test_no_sweep_while_the_queue_has_messages():
    _, _, exposure_list, _ = _make_hazard(status=Status.FAILED)

    assert _sweep(queue_message_count=5) == ([], [])


@pytest.mark.django_db
def test_auto_retrigger_count_survives_batch():
    _, _, _, (prev, detail) = _make_hazard(n_details=2, status=Status.FAILED)
    ExtractionData.objects.filter(pk=prev.pk).update(status=Status.SUCCESS)
    detail.metadata["auto_retrigger_count"] = 2
    detail.save(update_fields=["metadata"])

    response = MagicMock(status_code=200, content=b'{"value": 1}', headers={})
    with patch("requests.get", return_value=response):
        PDCExposureBatchTask(MagicMock()).handle([prev.pk, detail.pk])

    detail.refresh_from_db()
    assert detail.status == Status.SUCCESS
    # The batch rewrote the metadata after a finished snapshot
    assert detail.metadata["exposure_detail"]["prev_obj_id"] == prev.pk
    assert detail.metadata["auto_retrigger_count"] == 2


@pytest.mark.django_db
def test_exposure_list_without_transform_is_transformed():
    _, _, exposure_list, _ = _make_hazard()

    assert _sweep() == ([], [exposure_list.pk])


@pytest.mark.django_db
@pytest.mark.parametrize("newer", ["page", "polygon", "exposure_list", "snapshot"])
def test_exposure_list_with_newer_data_is_transformed_again(newer):
    page, polygon, exposure_list, (detail,) = _make_hazard()
    _make_transform(exposure_list, hours_ago=10)
    rows = {"page": page, "polygon": polygon, "exposure_list": exposure_list, "snapshot": detail}

    assert _sweep() == ([], [])

    ExtractionData.objects.filter(pk=rows[newer].pk).update(ended_at=timezone.now() - timedelta(hours=7))

    assert _sweep() == ([], [exposure_list.pk])
    exposure_list.refresh_from_db()
    assert exposure_list.metadata["auto_retransform_count"] == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status, hours_ago, is_transformed",
    [
        (Transform.Status.FAILED, 1, True),
        (Transform.Status.IN_PROGRESS, 1, False),
        (Transform.Status.IN_PROGRESS, 7, True),
        (Transform.Status.SUCCESS, 7, False),
    ],
    ids=["failed", "in_progress_1h", "in_progress_7h", "success"],
)
def test_failed_or_stuck_transform_is_transformed_again(status, hours_ago, is_transformed):
    _, _, exposure_list, _ = _make_hazard()
    Transform.objects.filter(pk=_make_transform(exposure_list, hours_ago=hours_ago).pk).update(status=status)

    assert [_sweep() for _ in range(4)] == (
        [([], [exposure_list.pk])] * 3 + [([], [])] if is_transformed else [([], [])] * 4
    )


@pytest.mark.django_db
def test_exposure_list_with_unfinished_snapshots_is_not_transformed():
    _, _, exposure_list, _ = _make_hazard(status=Status.PENDING)

    assert _sweep() == ([], [])


@pytest.mark.django_db
def test_cron_exposure_list_without_transform_is_not_transformed():
    _make_hazard(is_historical=False)

    assert _sweep() == ([], [])


@pytest.mark.django_db
def test_failed_polygon_is_fetched_again_and_only_its_list_is_transformed_again():
    page, polygon, exposure_list, _ = _make_hazard()
    _make_transform(exposure_list, hours_ago=10)
    other_list = _make(
        Type.EXPOSURE_LIST,
        parent=page,
        exposure_list=PDCExposurelistMetadata(hazard_uuid="uuid-2", hazard_id=2, geo_obj_id=None),
    )
    _make_transform(other_list, hours_ago=10)
    ExtractionData.objects.filter(pk=polygon.pk).update(status=Status.FAILED)

    assert _sweep() == ([polygon.pk], [])

    # The polygon task succeeds
    ExtractionData.objects.filter(pk=polygon.pk).update(status=Status.SUCCESS, ended_at=timezone.now())

    assert _sweep() == ([], [exposure_list.pk])
    exposure_list.refresh_from_db()
    assert exposure_list.metadata["auto_retrigger_count"] == 0


@pytest.mark.django_db
def test_failed_polygon_and_failed_list_are_queued_once_each():
    _, polygon, exposure_list, _ = _make_hazard()
    _make_transform(exposure_list)
    ExtractionData.objects.filter(pk__in=[polygon.pk, exposure_list.pk]).update(status=Status.FAILED)

    assert _sweep() == ([polygon.pk, exposure_list.pk], [])


@pytest.mark.django_db
def test_list_is_still_retried_after_three_transforms_again():
    _, _, exposure_list, _ = _make_hazard()
    for _ in range(3):
        Transform.objects.all().delete()
        assert _sweep() == ([], [exposure_list.pk])

    _make_transform(exposure_list)
    ExtractionData.objects.filter(pk=exposure_list.pk).update(status=Status.FAILED)

    assert _sweep() == ([exposure_list.pk], [])


@pytest.mark.django_db
@pytest.mark.parametrize("error, is_swept", [(NotFound("no queue"), True), (OperationalError("timed out"), False)])
def test_only_a_missing_queue_counts_as_empty(error, is_swept):
    _, _, exposure_list, _ = _make_hazard(status=Status.FAILED)
    _make_transform(exposure_list)
    conn = MagicMock(channel_errors=(NotFound,))
    conn.default_channel.queue_declare.side_effect = error

    with (
        patch("apps.etl.tasks.app.connection_for_write") as mock_connection,
        patch.object(PDCExtractionV2.task, "apply_async") as mock_extract,
    ):
        mock_connection.return_value.__enter__.return_value = conn
        trigger_pending_extraction()

    assert mock_extract.called == is_swept


@pytest.mark.django_db
def test_list_with_an_old_pending_and_a_failed_snapshot_is_queued_once():
    _, _, exposure_list, (pending, _) = _make_hazard(n_details=2, status=Status.FAILED)
    _make_transform(exposure_list)
    ExtractionData.objects.filter(pk=pending.pk).update(
        status=Status.PENDING, created_at=timezone.now() - timedelta(days=15)
    )

    assert _sweep() == ([exposure_list.pk], [])


@pytest.mark.django_db
@pytest.mark.parametrize("hours_ago, is_swept", [(1, False), (7, True)])
def test_pending_rows_wait_six_hours(hours_ago, is_swept):
    _, _, exposure_list, _ = _make_hazard()
    _make_transform(exposure_list)
    pending = _make(
        Type.EXPOSURE_LIST,
        status=Status.PENDING,
        exposure_list=PDCExposurelistMetadata(hazard_uuid="uuid-2", hazard_id=2, geo_obj_id=None),
    )
    ExtractionData.objects.filter(pk=pending.pk).update(created_at=timezone.now() - timedelta(hours=hours_ago))

    assert _sweep()[0] == ([pending.pk] if is_swept else [])


def _make_list(i: int, status=Status.SUCCESS, hours_ago: float = 12) -> ExtractionData:
    return _make(
        Type.EXPOSURE_LIST,
        status=status,
        hours_ago=hours_ago,
        exposure_list=PDCExposurelistMetadata(hazard_uuid=f"uuid-{i}", hazard_id=i, geo_obj_id=None),
    )


@pytest.mark.django_db
def test_row_without_counter_key_is_swept():
    exposure_list = _make_list(1, status=Status.FAILED)
    _make_transform(exposure_list)
    del exposure_list.metadata["auto_retrigger_count"]
    exposure_list.save(update_fields=["metadata"])

    assert _sweep() == ([exposure_list.pk], [])


@pytest.mark.django_db
@pytest.mark.parametrize("part", ["failed", "stale_transform"])
def test_at_most_pdc_sweep_limit_rows_per_run(part):
    assert etl_config.PDC_SWEEP_LIMIT == 1000
    exposure_lists = [_make_list(i, status=Status.FAILED if part == "failed" else Status.SUCCESS) for i in range(3)]
    if part == "failed":
        for exposure_list in exposure_lists:
            _make_transform(exposure_list)

    with patch.object(etl_config, "PDC_SWEEP_LIMIT", 2):
        extracted, transformed = _sweep()

    assert len(extracted if part == "failed" else transformed) == 2


@pytest.mark.django_db
@pytest.mark.parametrize("days_ago, is_transformed", [(179, True), (181, False)])
def test_stale_transforms_look_back_180_days(days_ago, is_transformed):
    exposure_list = _make_list(1)
    ExtractionData.objects.filter(pk=exposure_list.pk).update(created_at=timezone.now() - timedelta(days=days_ago))

    assert _sweep() == ([], [exposure_list.pk] if is_transformed else [])


@pytest.mark.django_db
@pytest.mark.parametrize("hours_ago, is_transformed", [(1, False), (7, True)])
def test_exposure_list_waits_six_hours_before_its_transform(hours_ago, is_transformed):
    exposure_list = _make_list(1, hours_ago=hours_ago)

    assert _sweep() == ([], [exposure_list.pk] if is_transformed else [])
