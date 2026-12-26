import json
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.test import override_settings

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
from apps.etl.models import ExtractionData
from apps.etl.mutations import run_pipeline_retrigger
from apps.etl.tests.common.base_settings_test import TEST_CACHES
from apps.etl.transform.sources.pdc import PDCTransformHandler

Status = ExtractionData.Status
EXTRACT_MODULE = "apps.etl.extraction.sources.pdc.extract"


def _make_extraction(type_: PDCExtractionMetaDataType, **kwargs) -> ExtractionData:
    return PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(url="https://example.com", type=type_, **kwargs),
        add_to_queue=False,
    )


def _make_snapshots(count: int) -> list[ExtractionData]:
    return [
        _make_extraction(
            PDCExtractionMetaDataType.EXPOSURE_DETAIL,
            exposure_detail=PdcExposureMetadata(exposure_id=str(i), hazard_uuid="uuid-1"),
        )
        for i in range(count)
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("during", ["fetch", "backoff_sleep"])
def test_batch_stops_on_soft_time_limit(during):
    snapshots = _make_snapshots(3)
    done = _make_snapshots(1)[0]
    done.mark_as_ended(Status.SUCCESS)
    fetch_error = SoftTimeLimitExceeded() if during == "fetch" else ValueError("boom")

    with (
        patch("requests.get", side_effect=fetch_error) as mock_get,
        patch(f"{EXTRACT_MODULE}.time.sleep", side_effect=SoftTimeLimitExceeded()),
        pytest.raises(SoftTimeLimitExceeded),
    ):
        PDCExposureBatchTask(MagicMock()).handle([done.pk, *(obj.pk for obj in snapshots)])

    assert mock_get.call_count == 1
    for obj in snapshots:
        obj.refresh_from_db()
    # The unfinished ones are FAILED, so they can be retriggered
    assert [obj.status for obj in snapshots] == [Status.FAILED] * 3
    done.refresh_from_db()
    assert done.status == Status.SUCCESS


@pytest.mark.django_db
@pytest.mark.parametrize("status_code, body", [(200, b"<html>maintenance</html>"), (200, b""), (204, b"")])
def test_snapshot_without_readable_data_fails_and_is_fetched_again(status_code, body, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    snapshot, next_snapshot = _make_snapshots(2)

    def response(status_code: int, body: bytes):
        return MagicMock(status_code=status_code, content=body, headers={"Content-Type": "application/json"})

    good = response(200, b'{"timestamp": 1}')
    bad_attempts = [response(status_code, body)] * (PDCExposureBatchTask.BATCH_ITEM_MAX_RETRIES + 1)
    task = PDCExposureBatchTask(MagicMock())

    def statuses():
        return [ExtractionData.objects.get(pk=obj.pk).status for obj in (snapshot, next_snapshot)]

    with (
        patch(f"{EXTRACT_MODULE}.time.sleep"),
        patch("requests.get", side_effect=[*bad_attempts, good, good]) as mock_get,
    ):
        task.handle([snapshot.pk, next_snapshot.pk])
        assert statuses() == [Status.FAILED, Status.SUCCESS]

        task.handle([snapshot.pk, next_snapshot.pk])
        assert statuses() == [Status.SUCCESS, Status.SUCCESS]

    assert mock_get.call_count == len(bad_attempts) + 2


@pytest.mark.django_db
def test_polygon_unexpected_error_is_reported_but_not_raised():
    polygon = _make_extraction(
        PDCExtractionMetaDataType.POLYGON,
        polygon=PdcPolygonMetadata(hazard_uuid="uuid-1", hazard_id=1, exposure_obj_id=None),
    )
    with patch("requests.get", side_effect=ValueError("boom")), patch(f"{EXTRACT_MODULE}.logger.exception") as mock_log:
        result = PDCExtractionV2.task.apply(args=(polygon.pk,))

    assert result.successful()
    mock_log.assert_called_once()
    polygon.refresh_from_db()
    assert polygon.status == Status.FAILED


@pytest.mark.django_db
def test_other_types_still_raise_unexpected_errors():
    exposure_list = _make_extraction(
        PDCExtractionMetaDataType.EXPOSURE_LIST,
        exposure_list=PDCExposurelistMetadata(hazard_uuid="uuid-1", hazard_id=1, geo_obj_id=None),
    )
    with patch("requests.get", side_effect=ValueError("boom")), patch.object(PDCTransformHandler.task, "apply_async"):
        result = PDCExtractionV2.task.apply(args=(exposure_list.pk,))

    assert isinstance(result.result, ValueError)
    exposure_list.refresh_from_db()
    assert exposure_list.status == Status.FAILED


@pytest.mark.django_db
@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CACHES=TEST_CACHES)
def test_polygon_unexpected_error_does_not_block_exposure_lists():
    page = _make_extraction(
        PDCExtractionMetaDataType.HAZARD,
        hazard=PdcHazardInputMetadata(pagination=Pagination(page=1, pagesize=100), restrictions=[]),
    )

    def _response(data):
        return MagicMock(status_code=200, content=json.dumps(data).encode(), headers={"Content-Type": "application/json"})

    def mock_get(url, *args, **kwargs):
        if "get_mags" in url:
            raise ValueError("boom")
        return _response([])

    hazards = [{"uuid": f"uuid-{i}", "hazard_ID": i} for i in range(2)]
    with (
        patch("requests.post", return_value=_response(hazards)),
        patch("requests.get", side_effect=mock_get),
        patch.object(PDCTransformHandler.task, "apply_async") as mock_transform,
    ):
        PDCExtractionV2.task.apply(args=(page.pk,))

    def statuses(type_):
        return list(ExtractionData.objects.filter(metadata__type=type_).values_list("status", flat=True))

    assert statuses(PDCExtractionMetaDataType.POLYGON) == [Status.FAILED] * 2
    assert statuses(PDCExtractionMetaDataType.EXPOSURE_LIST) == [Status.SUCCESS] * 2
    assert mock_transform.call_count == 2


@pytest.mark.django_db
@pytest.mark.parametrize("list_status, is_transformed", [(Status.SUCCESS, True), (Status.PENDING, False)])
def test_polygon_retrigger_transforms_its_exposure_list(list_status, is_transformed):
    exposure_list = _make_extraction(
        PDCExtractionMetaDataType.EXPOSURE_LIST,
        exposure_list=PDCExposurelistMetadata(hazard_uuid="uuid-1", hazard_id=1, geo_obj_id=None),
    )
    exposure_list.mark_as_ended(list_status)
    polygon = _make_extraction(
        PDCExtractionMetaDataType.POLYGON,
        polygon=PdcPolygonMetadata(hazard_uuid="uuid-1", hazard_id=1, exposure_obj_id=exposure_list.pk),
    )
    polygon.mark_as_ended(Status.FAILED)

    with (
        patch("apps.etl.mutations.chord"),
        patch("apps.etl.mutations.chain"),
        patch("apps.etl.mutations.trigger_pdc_transform.si") as mock_transform,
    ):
        run_pipeline_retrigger([polygon.pk])

    exposure_list_ids = mock_transform.call_args.args[1]
    assert exposure_list_ids == ([exposure_list.pk] if is_transformed else [])


@pytest.mark.django_db
def test_retrigger_transforms_even_when_a_step_fails():
    exposure_list = _make_extraction(
        PDCExtractionMetaDataType.EXPOSURE_LIST,
        exposure_list=PDCExposurelistMetadata(hazard_uuid="uuid-1", hazard_id=1, geo_obj_id=None),
    )
    exposure_list.mark_as_ended(Status.SUCCESS)
    snapshot = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url="https://example.com",
            type=PDCExtractionMetaDataType.EXPOSURE_DETAIL,
            exposure_detail=PdcExposureMetadata(exposure_id="1", hazard_uuid="uuid-1"),
        ),
        parent_extraction=exposure_list,
        add_to_queue=False,
    )
    snapshot.mark_as_ended(Status.FAILED)

    with patch("apps.etl.mutations.chord") as mock_chord:
        run_pipeline_retrigger([snapshot.pk])

    signatures = list(_walk(mock_chord.call_args.args[1]))
    transforms = [sig for sig in signatures if sig.task == "apps.etl.mutations.trigger_pdc_transform"]
    assert len(transforms) == 1
    assert transforms[0].args[1] == [exposure_list.pk]
    # Every step also has the transform as its errback
    steps = [sig for sig in signatures if sig.task == PDCExtractionV2.task.name]
    assert steps
    for step in steps:
        assert [(errback["task"], list(errback["args"])) for errback in step.options["link_error"]] == [
            (transforms[0].task, list(transforms[0].args))
        ]


def _walk(signature):
    """Every task signature in a Celery workflow"""
    children = [*getattr(signature, "tasks", []), *filter(None, [getattr(signature, "body", None)])]
    if not children:
        yield signature
    for child in children:
        yield from _walk(child)
