import json
import typing
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.core.files.base import ContentFile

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
from apps.etl.transform.sources.pdc import PDCTransformHandler
from main.celery import CeleryQueue

HAZARD_UUID = "62006159-a6da-45d8-b739-8d0940876fa1"
HAZARD_ID = 352320
EXPOSURE_ID = "1751032040.9863468"


def _make_exposure_detail_extraction(exposure_id: str) -> ExtractionData:
    return PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url=f"https://sentry.pdc.org/hp_srv/services/hazard/{HAZARD_UUID}/exposure/{exposure_id}",
            type=PDCExtractionMetaDataType.EXPOSURE_DETAIL,
            exposure_detail=PdcExposureMetadata(
                exposure_id=exposure_id,
                hazard_uuid=HAZARD_UUID,
                geojson_id=None,
            ),
        ),
        parent_extraction=None,
        add_to_queue=False,
    )


def _mock_response(data: dict, status_code: int = 200) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.content = json.dumps(data).encode("utf-8")
    response.headers = {"Content-Type": "application/json"}
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
    else:
        response.raise_for_status.side_effect = None
    return response


def _make_payload(marker: str, timestamp: str) -> dict:
    return {"hazardUuid": HAZARD_UUID, "impact": marker, "timestamp": timestamp}


@pytest.mark.django_db
def test_compute_exposure_detail_hash_ignores_timestamp():
    payload_a = _make_payload("same", "111")
    payload_b = _make_payload("same", "222")
    payload_c = _make_payload("different", "111")

    hash_a = PDCExposureBatchTask.compute_exposure_detail_hash(json.dumps(payload_a).encode())
    hash_b = PDCExposureBatchTask.compute_exposure_detail_hash(json.dumps(payload_b).encode())
    hash_c = PDCExposureBatchTask.compute_exposure_detail_hash(json.dumps(payload_c).encode())

    assert hash_a == hash_b
    assert hash_a != hash_c


@pytest.mark.django_db
def test_batch_task_marks_unchanged_data_and_resets_after_failure():
    # NOTE: Batch task doesn't transform; transform runs once on the EXPOSURE_LIST after all the batches
    # item_1: baseline (A)        -> changed;     revision_id=None
    # item_2: same content (A=T1) -> NO_CHANGE;   revision_id=item_1
    # item_3: content changed (B) -> changed;     revision_id=None
    # item_4: fetch fails (all retries) -> chain reset (its content is unknown)
    # item_5: same content (B=T3) -> changed;     revision_id=None
    item_1 = _make_exposure_detail_extraction("1000")
    item_2 = _make_exposure_detail_extraction("2000")
    item_3 = _make_exposure_detail_extraction("3000")
    item_4 = _make_exposure_detail_extraction("4000")
    item_5 = _make_exposure_detail_extraction("5000")

    responses_by_exposure_id = {
        "1000": _mock_response(_make_payload("A", "1")),
        "2000": _mock_response(_make_payload("A", "2")),
        "3000": _mock_response(_make_payload("B", "3")),
        "4000": _mock_response({}, status_code=500),
        "5000": _mock_response(_make_payload("B", "5")),
    }

    def mock_get(url, *args, **kwargs):
        exposure_id = url.rsplit("/", 1)[-1]
        return responses_by_exposure_id[exposure_id]

    with (
        patch("requests.get", side_effect=mock_get),
        patch("apps.etl.extraction.sources.pdc.extract.time.sleep"),
        patch.object(PDCTransformHandler.task, "apply_async") as mock_transform,
    ):
        PDCExposureBatchTask(celery_task=MagicMock()).handle([item_1.pk, item_2.pk, item_3.pk, item_4.pk, item_5.pk])

    item_1.refresh_from_db()
    item_2.refresh_from_db()
    item_3.refresh_from_db()
    item_4.refresh_from_db()
    item_5.refresh_from_db()

    # item_1: transform (no predecessor) -> revision_id not set
    assert item_1.status == ExtractionData.Status.SUCCESS
    assert item_1.source_validation_status != ExtractionData.ValidationStatus.NO_CHANGE

    # item_2: same content as item_1 -> NO_CHANGE; revision_id points to item_1
    assert item_2.status == ExtractionData.Status.SUCCESS
    assert item_2.source_validation_status == ExtractionData.ValidationStatus.NO_CHANGE
    assert item_2.file_hash == item_1.file_hash
    assert item_2.resp_data.name != item_1.resp_data.name
    assert item_2.revision_id == item_1

    # item_3: content changed -> transform; revision_id not set
    assert item_3.status == ExtractionData.Status.SUCCESS
    assert item_3.source_validation_status != ExtractionData.ValidationStatus.NO_CHANGE
    assert item_3.revision_id is None

    # item_4: fetch failed after all retries; hash chain reset
    assert item_4.status == ExtractionData.Status.FAILED

    # item_5: same content as item_3, but the chain was reset by item_4's failure -> changed
    assert item_5.status == ExtractionData.Status.SUCCESS
    assert item_5.source_validation_status != ExtractionData.ValidationStatus.NO_CHANGE
    assert item_5.file_hash == item_3.file_hash
    assert item_5.revision_id is None

    mock_transform.assert_not_called()


@pytest.mark.django_db
def test_failed_snapshot_breaks_the_hash_chain():
    # A, B (fails), A: the third snapshot is a change from B, so it must be kept
    items = [_make_exposure_detail_extraction(exposure_id) for exposure_id in ("1000", "2000", "3000")]
    responses_by_exposure_id = {
        "1000": _mock_response(_make_payload("A", "1")),
        "2000": _mock_response({}, status_code=500),
        "3000": _mock_response(_make_payload("A", "3")),
    }

    with (
        patch("requests.get", side_effect=lambda url, *a, **k: responses_by_exposure_id[url.rsplit("/", 1)[-1]]),
        patch("apps.etl.extraction.sources.pdc.extract.time.sleep"),
    ):
        PDCExposureBatchTask(celery_task=MagicMock()).handle([item.pk for item in items])

    for item in items:
        item.refresh_from_db()
    assert [item.status for item in items] == [
        ExtractionData.Status.SUCCESS,
        ExtractionData.Status.FAILED,
        ExtractionData.Status.SUCCESS,
    ]
    assert items[2].source_validation_status != ExtractionData.ValidationStatus.NO_CHANGE
    assert items[2].revision_id is None


@pytest.mark.django_db
def test_batch_task_restores_hash_chain_for_already_successful_items():
    # item_1 was already processed (e.g. on a previous run) and is SUCCESS with a known hash.
    item_1 = _make_exposure_detail_extraction("1000")
    item_1.mark_as_ended(ExtractionData.Status.SUCCESS)
    item_1.file_hash = "deadbeef"
    item_1.save(update_fields=["file_hash"])

    # item_2 is pending and, once fetched, hashes to the same value -> should be skipped.
    item_2 = _make_exposure_detail_extraction("2000")

    with (
        patch(
            "apps.etl.extraction.sources.pdc.extract.PDCExposureBatchTask.compute_exposure_detail_hash",
            return_value="deadbeef",
        ),
        patch("requests.get", side_effect=lambda url, *a, **k: _mock_response(_make_payload("A", "2"))),
        patch.object(PDCTransformHandler.task, "apply_async") as mock_transform,
    ):
        PDCExposureBatchTask(celery_task=MagicMock()).handle([item_1.pk, item_2.pk])

    item_2.refresh_from_db()
    item_1.refresh_from_db()
    assert item_2.status == ExtractionData.Status.SUCCESS
    assert item_2.source_validation_status == ExtractionData.ValidationStatus.NO_CHANGE
    assert item_2.resp_data.name != item_1.resp_data.name
    assert item_2.revision_id == item_1
    mock_transform.assert_not_called()


@pytest.mark.django_db
def test_handle_exposure_list_skips_when_all_children_already_succeeded():
    exp_list_extraction = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url=f"https://sentry.pdc.org/hp_srv/services/hazard/{HAZARD_UUID}/exposure",
            type=PDCExtractionMetaDataType.EXPOSURE_LIST,
            exposure_list={
                "hazard_uuid": HAZARD_UUID,
                "hazard_id": 1,
                "geo_obj_id": None,
            },
        ),
        parent_extraction=None,
        add_to_queue=False,
    )
    exp_list_extraction.resp_data.save("exposure_list.json", ContentFile(json.dumps(["1000"]).encode()))
    exp_list_extraction.mark_as_ended(ExtractionData.Status.SUCCESS)

    already_done = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url=f"https://sentry.pdc.org/hp_srv/services/hazard/{HAZARD_UUID}/exposure/1000",
            type=PDCExtractionMetaDataType.EXPOSURE_DETAIL,
            exposure_detail=PdcExposureMetadata(exposure_id="1000", hazard_uuid=HAZARD_UUID, geojson_id=None),
        ),
        parent_extraction=exp_list_extraction,
        add_to_queue=False,
    )
    already_done.mark_as_ended(ExtractionData.Status.SUCCESS)

    with patch("apps.etl.extraction.sources.pdc.extract.chord") as mock_chord:
        PDCExtractionV2(MagicMock(), exp_list_extraction.pk).handle_exposure_list(retrigger=False, failed_int=None)

    mock_chord.assert_not_called()


@pytest.mark.django_db
def test_rerun_of_a_finished_exposure_list_does_not_fetch_it_again():
    exp_list_extraction = _make_exposure_list_extraction()
    exp_list_extraction.resp_data.save("exposure_list.json", ContentFile(json.dumps(["1000"]).encode()))
    exp_list_extraction.mark_as_ended(ExtractionData.Status.SUCCESS)

    with (
        patch("requests.get", return_value=_mock_response(["1000"])) as mock_get,
        patch("apps.etl.extraction.sources.pdc.extract.chord"),
    ):
        PDCExtractionV2(MagicMock(), exp_list_extraction.pk).handle()

    mock_get.assert_not_called()
    exp_list_extraction.refresh_from_db()
    assert exp_list_extraction.status == ExtractionData.Status.SUCCESS


@pytest.mark.django_db
def test_handle_exposure_list_transforms_once_after_all_batches():
    exp_list_extraction = _make_exposure_list_extraction()
    exp_list_extraction.resp_data.save("exposure_list.json", ContentFile(json.dumps(["1000", "2000", "3000"]).encode()))
    exp_list_extraction.mark_as_ended(ExtractionData.Status.SUCCESS)

    with (
        patch("apps.etl.extraction.sources.pdc.extract.chord") as mock_chord,
        patch.object(PDCExposureBatchTask, "BATCH_SIZE", 2),
    ):
        PDCExtractionV2(MagicMock(), exp_list_extraction.pk).handle_exposure_list(retrigger=False, failed_int=None)

    detail_pks = list(ExtractionData.objects.filter(parent=exp_list_extraction).order_by("id").values_list("pk", flat=True))
    assert len(detail_pks) == 3

    # Header: exposure detail batches
    header = mock_chord.call_args.args[0]
    assert [list(task.args[0]) for task in header] == [detail_pks[:2], detail_pks[2:]]

    # Body: a single transform on the EXPOSURE_LIST (also used when a batch fails)
    body = mock_chord.return_value.call_args.args[0]
    assert body.task == PDCTransformHandler.task.name
    assert tuple(body.args) == (exp_list_extraction.pk,)
    assert body.immutable
    assert body.options["queue"] == CeleryQueue.TRANSFORM
    errbacks = body.options["link_error"]
    assert len(errbacks) == 1
    assert errbacks[0]["task"] == PDCTransformHandler.task.name
    assert tuple(errbacks[0]["args"]) == (exp_list_extraction.pk,)
    assert errbacks[0]["options"]["queue"] == CeleryQueue.TRANSFORM


def _make_exposure_list_extraction() -> ExtractionData:
    return PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url=f"https://sentry.pdc.org/hp_srv/services/hazard/{HAZARD_UUID}/exposure",
            type=PDCExtractionMetaDataType.EXPOSURE_LIST,
            exposure_list=PDCExposurelistMetadata(hazard_uuid=HAZARD_UUID, hazard_id=1, geo_obj_id=None),
        ),
        parent_extraction=None,
        add_to_queue=False,
    )


@pytest.mark.django_db
def test_exposure_list_without_data_still_triggers_transform():
    exp_list_extraction = _make_exposure_list_extraction()

    with (
        patch("requests.get", return_value=_mock_response([])),
        patch.object(PDCTransformHandler.task, "apply_async") as mock_transform,
    ):
        PDCExtractionV2(MagicMock(), exp_list_extraction.pk).handle()

    exp_list_extraction.refresh_from_db()
    assert exp_list_extraction.status == ExtractionData.Status.SUCCESS
    mock_transform.assert_called_once_with((exp_list_extraction.pk,), queue=CeleryQueue.TRANSFORM)


# PDC answers 404 to the exposure list of a hazard that has no exposure data
EXPOSURE_LIST_NOT_FOUND = {"status": "NOT_FOUND", "message": f"Hazard uuid {{{HAZARD_UUID}}} not found."}


@pytest.mark.django_db
def test_exposure_list_404_ends_no_data_without_retry():
    exp_list_extraction = _make_exposure_list_extraction()

    with (
        patch("requests.get", return_value=_mock_response(EXPOSURE_LIST_NOT_FOUND, status_code=404)) as mock_get,
        patch.object(PDCTransformHandler.task, "apply_async") as mock_transform,
        patch("apps.etl.extraction.sources.base.handler.logger.error") as mock_log_error,
    ):
        PDCExtractionV2.task.apply(args=(exp_list_extraction.pk,))

    assert mock_get.call_count == 1
    mock_log_error.assert_not_called()
    exp_list_extraction.refresh_from_db()
    assert exp_list_extraction.status == ExtractionData.Status.SUCCESS
    assert exp_list_extraction.source_validation_status == ExtractionData.ValidationStatus.NO_DATA
    assert exp_list_extraction.attempt_no == 0
    assert exp_list_extraction.resp_code == 404
    mock_transform.assert_called_once_with((exp_list_extraction.pk,), queue=CeleryQueue.TRANSFORM)


def _mock_html_response(status_code: int) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.content = b"<html><body><h1>HTTP Status 404 - Not Found</h1></body></html>"
    response.headers = {"Content-Type": "text/html"}
    response.raise_for_status.side_effect = requests.HTTPError(response=response)
    return response


@pytest.mark.django_db
@pytest.mark.parametrize(
    "response",
    [
        _mock_html_response(404),  # not from the PDC app (eg: a proxy or a restarting server)
        _mock_response({"status": "ERROR"}, status_code=404),
        _mock_response({"status": "ERROR"}, status_code=500),
    ],
)
def test_exposure_list_error_other_than_pdc_not_found_fails_and_keeps_its_code(response):
    exp_list_extraction = _make_exposure_list_extraction()

    with (
        patch("requests.get", return_value=response) as mock_get,
        patch.object(PDCTransformHandler.task, "apply_async"),
        patch("apps.etl.extraction.sources.base.handler.logger.error") as mock_log_error,
    ):
        PDCExtractionV2.task.apply(args=(exp_list_extraction.pk,))

    assert mock_get.call_count > 1  # retried
    assert mock_log_error.called == (response.status_code == 404)
    exp_list_extraction.refresh_from_db()
    assert exp_list_extraction.status == ExtractionData.Status.FAILED
    assert exp_list_extraction.source_validation_status != ExtractionData.ValidationStatus.NO_DATA
    assert exp_list_extraction.resp_code == response.status_code


def _make_transform_ready_hazard(
    snapshots: list[tuple[str, float, typing.Literal[ExtractionData.Status.SUCCESS, ExtractionData.Status.FAILED], int]],
):
    """
    Create hazard -> (geojson, exposure list -> exposure details) extractions ready for transform.
    snapshots: (exposure_id, timestamp, status, source_validation_status)
    """
    from django.conf import settings

    dataset_dir = settings.BASE_DIR / "apps/etl/tests/dataset/pdc"
    # NOTE: Dataset files are keyed by exposure id / hazard id
    with open(dataset_dir / "exposure_detail.json") as f:
        exposure_detail = json.load(f)[EXPOSURE_ID]
    with open(dataset_dir / "hazard_geo.geojson") as f:
        geo_data = json.load(f)[str(HAZARD_ID)]

    hazard_extraction = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url="https://sentry.pdc.org/hp_srv/services/hazards/t/json/search_hazard",
            type=PDCExtractionMetaDataType.HAZARD,
            hazard=PdcHazardInputMetadata(pagination=Pagination(page=1, pagesize=100), restrictions=[]),
        ),
        parent_extraction=None,
        add_to_queue=False,
    )
    hazard_extraction.resp_data.save("hazard.json", ContentFile((dataset_dir / "hazard_data.json").read_bytes()))
    hazard_extraction.mark_as_ended(ExtractionData.Status.SUCCESS)

    geo_extraction = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url="https://sentry.pdc.org/hp_srv/services/mags/1/json/get_mags?hazard_id=1",
            type=PDCExtractionMetaDataType.POLYGON,
            polygon=PdcPolygonMetadata(hazard_uuid=HAZARD_UUID, hazard_id=1, exposure_obj_id=None),
        ),
        parent_extraction=hazard_extraction,
        add_to_queue=False,
    )
    geo_extraction.resp_data.save("geo.json", ContentFile(json.dumps(geo_data).encode()))
    geo_extraction.mark_as_ended(ExtractionData.Status.SUCCESS)

    exp_list_extraction = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url=f"https://sentry.pdc.org/hp_srv/services/hazard/{HAZARD_UUID}/exposure",
            type=PDCExtractionMetaDataType.EXPOSURE_LIST,
            exposure_list=PDCExposurelistMetadata(hazard_uuid=HAZARD_UUID, hazard_id=1, geo_obj_id=geo_extraction.pk),
        ),
        parent_extraction=hazard_extraction,
        add_to_queue=False,
    )
    exp_list_extraction.resp_data.save("exposure_list.json", ContentFile(json.dumps([s[0] for s in snapshots]).encode()))
    exp_list_extraction.mark_as_ended(ExtractionData.Status.SUCCESS)

    detail_extractions = []
    for exposure_id, timestamp, status, validation_status in snapshots:
        detail = PDCExtractionV2.init_extraction(
            metadata=PDCExtractionMetadata(
                url=f"https://sentry.pdc.org/hp_srv/services/hazard/{HAZARD_UUID}/exposure/{exposure_id}",
                type=PDCExtractionMetaDataType.EXPOSURE_DETAIL,
                exposure_detail=PdcExposureMetadata(
                    exposure_id=exposure_id, hazard_uuid=HAZARD_UUID, geojson_id=geo_extraction.pk
                ),
            ),
            parent_extraction=exp_list_extraction,
            add_to_queue=False,
        )
        if status == ExtractionData.Status.SUCCESS:
            detail.resp_data.save(
                f"exposure_{exposure_id}.json", ContentFile(json.dumps({**exposure_detail, "timestamp": timestamp}).encode())
            )
        detail.source_validation_status = validation_status
        detail.save(update_fields=["source_validation_status"])
        detail.mark_as_ended(status)
        detail_extractions.append(detail)
    return exp_list_extraction, detail_extractions


@pytest.mark.django_db
def test_transform_creates_event_and_hazard_once_for_all_snapshots():
    from django.test import override_settings

    from apps.etl.models import PyStacLoadData, Transform

    success, failed = ExtractionData.Status.SUCCESS, ExtractionData.Status.FAILED
    no_validation, no_change = ExtractionData.ValidationStatus.NO_VALIDATION, ExtractionData.ValidationStatus.NO_CHANGE
    exp_list_extraction, details = _make_transform_ready_hazard(
        [
            ("3000", 1751032300.0, success, no_validation),  # changed
            ("2000", 1751032200.0, success, no_change),  # unchanged: skipped
            ("1500", 1751032150.0, failed, no_validation),  # failed: skipped
            ("1000", 1751032100.0, success, no_validation),  # changed
        ]
    )

    # The unchanged snapshot points to the snapshot it repeats, same as the batch task does
    details[1].revision_id = details[3]
    details[1].save(update_fields=["revision_id"])

    with override_settings(TRANSFORM_SUCCESS_RATE=20):
        # NOTE: Transform of an EXPOSURE_DETAIL (eg: retrigger of older transforms) resolves to its EXPOSURE_LIST
        PDCTransformHandler.task(details[0].pk)

    transforms = Transform.objects.all()
    assert [t.extraction.pk for t in transforms] == [exp_list_extraction.pk]
    assert transforms[0].status == Transform.Status.SUCCESS

    def items_by_type():
        result = {}
        for row in PyStacLoadData.objects.all():
            result.setdefault(row.item_type, []).append(row)
        return result

    rows = items_by_type()
    assert len(rows[PyStacLoadData.ItemType.EVENT]) == 1
    assert len(rows[PyStacLoadData.ItemType.HAZARD]) == 1

    impact_ids = [row.item_id for row in rows[PyStacLoadData.ItemType.IMPACT]]
    assert len(impact_ids) == len(set(impact_ids))
    impact_timestamps = {item_id.split(f"{HAZARD_UUID}-")[1].split("-")[1] for item_id in impact_ids}
    assert impact_timestamps == {"1751032300000", "1751032100000"}

    # Event links to the impact items of all the changed snapshots
    event_item = rows[PyStacLoadData.ItemType.EVENT][0].item
    linked_impacts = {link["href"].rsplit("/", 1)[-1] for link in event_item["links"] if link.get("roles") == ["impact"]}
    assert linked_impacts == set(impact_ids)

    # Re-transform (eg: retrigger) replaces the pending items instead of duplicating them
    with override_settings(TRANSFORM_SUCCESS_RATE=20):
        PDCTransformHandler.task(exp_list_extraction.pk)

    rows_after = items_by_type()
    assert Transform.objects.count() == 1
    assert len(rows_after[PyStacLoadData.ItemType.EVENT]) == 1
    assert len(rows_after[PyStacLoadData.ItemType.HAZARD]) == 1
    assert sorted(row.item_id for row in rows_after[PyStacLoadData.ItemType.IMPACT]) == sorted(impact_ids)


@pytest.mark.django_db
@pytest.mark.parametrize("polygon", ["valid", "failed", "no_data", "empty_file", "missing"])
def test_transform_does_not_need_the_polygon(polygon):
    from django.test import override_settings

    from apps.etl.models import PyStacLoadData, Transform

    exp_list_extraction, _ = _make_transform_ready_hazard(
        [("1000", 1751032100.0, ExtractionData.Status.SUCCESS, ExtractionData.ValidationStatus.NO_VALIDATION)]
    )
    geo_extraction = ExtractionData.objects.get(metadata__type=PDCExtractionMetaDataType.POLYGON)
    match polygon:
        case "failed":
            geo_extraction.mark_as_ended(ExtractionData.Status.FAILED)
        case "no_data":
            geo_extraction.resp_data = None
            geo_extraction.save(update_fields=["resp_data"])
        case "empty_file":
            geo_extraction.resp_data.save("geo.json", ContentFile(b""))
        case "missing":
            geo_extraction.delete()

    with override_settings(TRANSFORM_SUCCESS_RATE=20):
        PDCTransformHandler.task(exp_list_extraction.pk)

    assert Transform.objects.get().status == Transform.Status.SUCCESS
    for item_type in PyStacLoadData.ItemType.EVENT, PyStacLoadData.ItemType.HAZARD, PyStacLoadData.ItemType.IMPACT:
        assert PyStacLoadData.objects.filter(item_type=item_type).exists()

    has_map = any("Maps" in row.item["assets"] for row in PyStacLoadData.objects.all())
    if polygon == "valid":
        assert has_map
    elif polygon != "empty_file":
        assert not has_map


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["geocoder_down", "hazard_missing_from_page"])
def test_failed_retransform_keeps_the_pending_items(failure):
    from apps.etl.models import PyStacLoadData, Transform

    exp_list_extraction, _ = _make_transform_ready_hazard([])
    PDCTransformHandler.task(exp_list_extraction.pk)
    pending_ids = set(PyStacLoadData.objects.values_list("id", flat=True))
    assert len(pending_ids) == 2  # event and hazard

    if failure == "geocoder_down":
        with patch("pystac_monty.geocoding.requests.get", side_effect=requests.ConnectionError("down")):
            PDCTransformHandler.task(exp_list_extraction.pk)
    else:
        exp_list_extraction.parent.resp_data.save("hazard.json", ContentFile(b"[]"))
        PDCTransformHandler.task(exp_list_extraction.pk)

    assert Transform.objects.get().status == Transform.Status.FAILED
    assert set(PyStacLoadData.objects.values_list("id", flat=True)) == pending_ids


@pytest.mark.django_db
def test_transform_removes_the_note_of_an_earlier_skip():
    from apps.etl.models import Transform

    exp_list_extraction, _ = _make_transform_ready_hazard([])
    Transform.objects.create(
        extraction=exp_list_extraction,
        trace_id=exp_list_extraction.trace_id,
        metadata={"skipped": {"reason": "other_exposure_list", "exposure_list_id": 1}},
    )

    PDCTransformHandler.task(exp_list_extraction.pk)

    assert set(Transform.objects.get().metadata) == {"summary"}


@pytest.mark.django_db
def test_exposure_list_404_transforms_with_hazard_data_only():
    from django.test import override_settings

    from apps.etl.models import PyStacLoadData, Transform

    exp_list_extraction, _ = _make_transform_ready_hazard([])
    exp_list_extraction.resp_data = None
    exp_list_extraction.status = ExtractionData.Status.PENDING
    exp_list_extraction.save(update_fields=["resp_data", "status"])

    with (
        override_settings(TRANSFORM_SUCCESS_RATE=20),
        patch("requests.get", return_value=_mock_response(EXPOSURE_LIST_NOT_FOUND, status_code=404)),
        patch.object(PDCTransformHandler.task, "apply_async", side_effect=lambda args, **_: PDCTransformHandler.task(*args)),
    ):
        PDCExtractionV2.task.apply(args=(exp_list_extraction.pk,))

    exp_list_extraction.refresh_from_db()
    assert exp_list_extraction.status == ExtractionData.Status.SUCCESS
    assert exp_list_extraction.source_validation_status == ExtractionData.ValidationStatus.NO_DATA
    assert Transform.objects.get().status == Transform.Status.SUCCESS
    assert sorted(PyStacLoadData.objects.values_list("item_type", flat=True)) == sorted(
        [PyStacLoadData.ItemType.EVENT, PyStacLoadData.ItemType.HAZARD]
    )
