"""
PDC end-to-end: celery runs in place on the real database, HTTP comes from the cassettes in apps/etl/tests/cassettes/pdc
"""

import json
from collections import Counter
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest
import requests
from celery.exceptions import SoftTimeLimitExceeded
from django.utils import timezone

from apps.etl.etl_tasks.pdc import (
    PDC_CRON_END_MARGIN,
    extract_and_transform_historical_pdc_data,
    extract_and_transform_pdc_latest_data,
)
from apps.etl.extraction.sources.pdc.extract import (
    PDC_HAZARD_ORDER,
    PDCExposureBatchTask,
    PDCExtractionMetaDataType,
    PDCExtractionV2,
)
from apps.etl.load.sources.base import load_data
from apps.etl.models import ExtractionData, PyStacLoadData, Transform
from apps.etl.mutations import run_pipeline_retrigger, run_transform_retrigger
from apps.etl.tasks import trigger_pending_extraction
from apps.etl.transform.sources.pdc import PDCTransformHandler
from main.celery import CeleryQueue
from main.configs import etl_config
from utils.celery import RetryableTask

# Same as scripts/build_pdc_cassettes.py
H1 = "62006159-a6da-45d8-b739-8d0940876fa1"
H2 = "dff99115-8fde-4def-9b2e-a9e7e7b1c844"
FIX_WINDOW = (date(2025, 6, 1), date(2025, 8, 1))
PAGING_WINDOW = (date(2024, 1, 1), date(2024, 2, 1))
FULL_PAGE_WINDOW = (date(2024, 3, 1), date(2024, 4, 1))
CRON_START = date(2025, 6, 1)
CRON_NOW = datetime(2025, 7, 1)

HAZARD_ONLY = Counter({"pdc-events": 1, "pdc-hazards": 1})
ONE_SNAPSHOT = Counter({"pdc-events": 1, "pdc-hazards": 1, "pdc-impacts": 19})

Status = ExtractionData.Status
Type = PDCExtractionMetaDataType
EXTRACT = PDCExtractionV2.task.name
BATCH = PDCExposureBatchTask.task.name
TRANSFORM = PDCTransformHandler.task.name


def run_historical(start: date = FIX_WINDOW[0], end: date = FIX_WINDOW[1]):
    extract_and_transform_historical_pdc_data(start_date=start, end_date=end)


def run_cron(end: datetime = CRON_NOW):
    """Run the cron so that its window ends at end"""

    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return end + PDC_CRON_END_MARGIN

    with patch("apps.etl.etl_tasks.pdc.datetime", Now), patch.object(etl_config, "PDC_START_DATE", CRON_START):
        extract_and_transform_pdc_latest_data()


def rows(type_: Type, **filters):
    return ExtractionData.objects.filter(metadata__type=type_, **filters).order_by("id")


def exposure_lists(hazard_uuid: str):
    return rows(Type.EXPOSURE_LIST, metadata__exposure_list__hazard_uuid=hazard_uuid)


def load_rows(**filters):
    return PyStacLoadData.objects.filter(**filters).order_by("id")


def items(hazard_uuid: str | None = None, **filters) -> Counter:
    """Load rows by collection"""
    if hazard_uuid:
        filters["transform_id__extraction__metadata__exposure_list__hazard_uuid"] = hazard_uuid
    return Counter(load_rows(**filters).values_list("collection_id", flat=True))


def event_assets(hazard_uuid: str) -> set[str]:
    event = load_rows(
        transform_id__extraction__metadata__exposure_list__hazard_uuid=hazard_uuid, collection_id="pdc-events"
    ).get()
    return set(event.item["assets"])


# Paging


@pytest.mark.vcr("test_historical_chunk_over_three_pages.page-2.yaml", "test_historical_chunk_over_three_pages.page-3.yaml")
def test_historical_chunk_over_three_pages(tasks, vcr):
    run_historical(*PAGING_WINDOW)

    pages = list(rows(Type.HAZARD))
    assert [page.metadata["hazard"]["pagination"]["page"] for page in pages] == [1, 2, 3]
    assert [page.metadata["hazard"]["prev_hazard_page_obj_id"] for page in pages] == [None, pages[0].pk, pages[1].pk]
    assert [page.parent_id for page in pages] == [None] * 3
    assert [rows(Type.EXPOSURE_LIST, parent=page).count() for page in pages] == [100, 100, 37]
    assert [rows(Type.POLYGON, parent=page).count() for page in pages] == [100, 100, 37]
    assert set(ExtractionData.objects.values_list("status", "metadata__is_historical")) == {(Status.SUCCESS, True)}
    # The hazards are warnings, so the transforms make no items
    assert Counter(Transform.objects.values_list("status", "metadata__summary__skipped_rows")) == {
        (Transform.Status.SUCCESS, 1): 237
    }

    searches = [json.loads(request.body) for request in vcr.requests if request.uri.endswith("search_hazard")]
    assert [search["pagination"]["page"] for search in searches] == [1, 2, 3]
    assert [search["order"] for search in searches] == [PDC_HAZARD_ORDER] * 3
    assert vcr.all_played


@pytest.mark.vcr("test_exactly_100_results_then_an_empty_page_and_a_rerun.rerun.yaml")
def test_exactly_100_results_then_an_empty_page_and_a_rerun(tasks, vcr):
    run_historical(*FULL_PAGE_WINDOW)

    page_1, page_2 = rows(Type.HAZARD)
    assert page_2.metadata["hazard"]["prev_hazard_page_obj_id"] == page_1.pk
    assert page_2.status == Status.SUCCESS
    assert not ExtractionData.objects.filter(parent=page_2).exists()
    assert rows(Type.EXPOSURE_LIST).count() == 100

    # A re-run of page 1 (retry, retrigger, sweeper) reuses its next page and its children
    row_count, transform_count = ExtractionData.objects.count(), Transform.objects.count()
    PDCExtractionV2.retrigger(page_1)

    assert rows(Type.HAZARD).count() == 2
    assert ExtractionData.objects.count() == row_count
    assert Transform.objects.count() == transform_count
    assert vcr.all_played


# Failures


@pytest.mark.vcr
def test_rate_limit_storm_then_recovery(tasks, vcr):
    run_historical()

    page = rows(Type.HAZARD).get()
    assert (page.status, page.attempt_no) == (Status.SUCCESS, 3)
    assert items(H1) == ONE_SNAPSHOT
    assert items(H2) == HAZARD_ONLY
    assert vcr.all_played


@pytest.mark.vcr
def test_rate_limited_on_every_attempt_ends_failed(tasks, vcr):
    run_historical()

    page = ExtractionData.objects.get()
    assert (page.status, page.attempt_no) == (Status.FAILED, PDCExtractionV2.MAX_RATE_LIMIT_RETRY_LIMIT)
    assert vcr.play_count == PDCExtractionV2.MAX_RATE_LIMIT_RETRY_LIMIT + 1
    assert vcr.all_played


@pytest.mark.vcr
@pytest.mark.parametrize("error", ["5xx", "timeout"])
def test_failed_exposure_list_still_transforms_the_hazard(tasks, vcr, error):
    get = requests.get
    timeouts = []

    def get_or_time_out(url, *args, **kwargs):
        # A cassette can't hold a timeout
        if error == "timeout" and url.endswith(f"hazard/{H1}/exposure"):
            timeouts.append(url)
            raise requests.exceptions.Timeout
        return get(url, *args, **kwargs)

    with patch("requests.get", get_or_time_out):
        run_historical()

    exposure_list = exposure_lists(H1).get()
    assert (exposure_list.status, exposure_list.attempt_no) == (Status.FAILED, PDCExtractionV2.MAX_RETRY_LIMIT)
    assert len(timeouts) == (PDCExtractionV2.MAX_RETRY_LIMIT + 1 if error == "timeout" else 0)
    assert items(H1) == HAZARD_ONLY
    assert items(H2) == HAZARD_ONLY
    assert vcr.all_played


@pytest.mark.vcr
@pytest.mark.parametrize("retry_after", ["http-date", "decimal"])
def test_retry_after_that_is_not_whole_seconds(tasks, vcr, retry_after):
    backoff = RetryableTask.exponential_backoff_with_jitter
    with patch.object(RetryableTask, "exponential_backoff_with_jitter", wraps=backoff) as mock_backoff:
        run_historical()

    page = rows(Type.HAZARD).get()
    assert (page.status, page.attempt_no) == (Status.SUCCESS, 1)
    assert mock_backoff.called
    assert items(H1) == ONE_SNAPSHOT
    assert vcr.all_played


@pytest.mark.vcr
def test_exposure_list_404_is_no_data(tasks, vcr):
    run_historical()

    exposure_list = exposure_lists(H1).get()
    assert (exposure_list.status, exposure_list.source_validation_status, exposure_list.attempt_no) == (
        Status.SUCCESS,
        ExtractionData.ValidationStatus.NO_DATA,
        0,
    )
    assert transformed(tasks).count(exposure_list.pk) == 1
    assert items(H1) == HAZARD_ONLY
    assert items(H2) == HAZARD_ONLY

    # The sweeper leaves it alone
    now = timezone.now()
    ExtractionData.objects.update(started_at=now - timedelta(hours=12), ended_at=now - timedelta(hours=12))
    Transform.objects.update(started_at=now - timedelta(hours=10))
    tasks.clear()
    with patch("apps.etl.tasks.get_queue_message_count", return_value=0):
        trigger_pending_extraction()

    assert tasks == []
    assert vcr.all_played


@pytest.mark.vcr
def test_failed_polygon_does_not_block_exposure_lists(tasks, vcr):
    run_historical()

    polygon = rows(Type.POLYGON, metadata__polygon__hazard_uuid=H1).get()
    assert (polygon.status, polygon.attempt_no) == (Status.FAILED, PDCExtractionV2.MAX_RETRY_LIMIT)
    assert set(rows(Type.EXPOSURE_LIST).values_list("status", flat=True)) == {Status.SUCCESS}
    assert set(rows(Type.EXPOSURE_DETAIL).values_list("status", flat=True)) == {Status.SUCCESS}
    assert items(H1) == ONE_SNAPSHOT
    assert "Maps" not in event_assets(H1)
    assert "Maps" in event_assets(H2)
    assert vcr.all_played


@pytest.mark.vcr
def test_snapshot_after_a_failed_snapshot_is_compared_again(tasks, vcr):
    run_historical()

    snapshots = list(rows(Type.EXPOSURE_DETAIL))
    assert [snapshot.status for snapshot in snapshots] == [Status.SUCCESS, Status.FAILED, Status.SUCCESS]
    # The third has the content of the first, but the failed one in between could have changed it
    assert snapshots[2].source_validation_status != ExtractionData.ValidationStatus.NO_CHANGE
    assert items(H1)["pdc-impacts"] == 2 * ONE_SNAPSHOT["pdc-impacts"]
    assert vcr.all_played


@pytest.mark.vcr
def test_soft_time_limit_in_batch_marks_unfinished_snapshots_failed(tasks, vcr, sleep):
    def time_limit_during_backoff(seconds):
        if seconds != PDCExtractionV2.HISTORICAL_REQUEST_DELAY:
            raise SoftTimeLimitExceeded

    sleep.side_effect = time_limit_during_backoff
    run_historical()

    snapshots = rows(Type.EXPOSURE_DETAIL)
    assert [snapshot.status for snapshot in snapshots] == [Status.SUCCESS, Status.FAILED, Status.FAILED]
    assert items(H1) == ONE_SNAPSHOT
    assert vcr.all_played


def transformed(tasks) -> list[int]:
    return [args[0] for name, args, _, _ in tasks if name == TRANSFORM]


def load(**kwargs) -> list[int]:
    """Ids of the load rows that load_data sends to eoAPI"""
    with (
        patch.object(etl_config, "EOAPI_STAC_API_INTERNAL", "http://eoapi"),
        patch("apps.etl.load.sources.base.load_collections", return_value=["pdc-events", "pdc-hazards", "pdc-impacts"]),
        patch("apps.etl.load.sources.base.send_post_request_to_stac_api") as mock_send,
    ):
        load_data(**kwargs)
    return [call.kwargs["py_stac_obj"].pk for call in mock_send.call_args_list]


# Re-extraction: a historical run over hazards that the cron fetched already


@pytest.mark.vcr
@pytest.mark.default_cassette("cron_then_historical")
def test_historical_run_over_old_cron_rows_keeps_the_newest(tasks, vcr):
    run_cron()
    run_historical()

    cron_list, historical_list = exposure_lists(H1)
    assert (cron_list.metadata["is_historical"], historical_list.metadata["is_historical"]) == (False, True)
    assert items(transform_id__extraction=historical_list) == ONE_SNAPSHOT
    held = list(load_rows(is_historical=True))

    # The cron list is transformed again (retrigger, sweeper), after the newer historical fetch
    run_transform_retrigger([Transform.objects.get(extraction=cron_list).pk])

    transform = Transform.objects.get(extraction=cron_list)
    assert transform.metadata["skipped"] == {"reason": "other_exposure_list", "exposure_list_id": historical_list.pk}
    assert not load_rows(transform_id__extraction=cron_list).exists()
    assert list(load_rows(is_historical=True)) == held
    assert vcr.all_played


@pytest.mark.vcr
@pytest.mark.default_cassette("cron_then_historical")
def test_byte_identical_snapshots_across_runs_are_kept(tasks, vcr):
    run_cron()
    run_historical()

    cron_snapshot, historical_snapshot = rows(Type.EXPOSURE_DETAIL)
    assert historical_snapshot.file_hash == cron_snapshot.file_hash
    assert items(transform_id__extraction=historical_snapshot.parent) == ONE_SNAPSHOT
    assert vcr.all_played


@pytest.mark.vcr
@pytest.mark.default_cassette("cron_then_historical")
def test_historical_load_rows_are_held_until_pushed(tasks, vcr):
    run_cron()
    run_historical()

    cron = list(load_rows(is_historical=False).values_list("id", flat=True))
    held = list(load_rows(is_historical=True).values_list("id", flat=True))
    assert items(is_historical=False) == items(is_historical=True) == ONE_SNAPSHOT + HAZARD_ONLY
    assert load() == cron
    assert load(load_filters={"is_historical": True}) == held
    assert vcr.all_played


@pytest.mark.vcr
@pytest.mark.default_cassette("cron_then_historical")
def test_runs_use_their_own_queues(tasks, vcr):
    run_cron()
    cron = {(name, queue) for name, _, queue, _ in tasks}
    tasks.clear()
    run_historical()
    historical = {(name, queue) for name, _, queue, _ in tasks}

    assert cron == {
        (EXTRACT, CeleryQueue.PDC_EXTRACTION),
        (BATCH, CeleryQueue.PDC_EXTRACTION),
        (TRANSFORM, CeleryQueue.TRANSFORM),
    }
    assert historical == {
        (EXTRACT, CeleryQueue.PDC_HISTORICAL_EXTRACTION),
        (BATCH, CeleryQueue.PDC_HISTORICAL_EXTRACTION),
        (TRANSFORM, CeleryQueue.PDC_HISTORICAL_TRANSFORM),
    }
    assert vcr.all_played


@pytest.mark.vcr
def test_historical_rows_do_not_move_the_cron_start_date(tasks, vcr):
    run_cron()
    run_historical(date(2025, 1, 1), date(2030, 1, 1))
    # The cassette has this search from CRON_NOW, not from 2030
    run_cron(datetime(2025, 7, 2))

    assert rows(Type.HAZARD).last().metadata["hazard"]["restrictions"][0][0] == {
        "searchType": "GREATER_THAN",
        "createDate": str(int(CRON_NOW.timestamp() * 1000) - 1),
        "typeId": None,
        "categoryId": None,
    }
    assert vcr.all_played


# Retriggers


@pytest.mark.vcr
@pytest.mark.parametrize("failed", ["page", "polygon", "exposure_list", "snapshot"])
def test_retrigger_fetches_only_the_failed_row(tasks, vcr, failed):
    run_historical()
    row = {
        "page": rows(Type.HAZARD),
        "polygon": rows(Type.POLYGON, metadata__polygon__hazard_uuid=H1),
        "exposure_list": exposure_lists(H1),
        "snapshot": rows(Type.EXPOSURE_DETAIL),
    }[failed].get()
    assert row.status == Status.FAILED

    tasks.clear()
    run_pipeline_retrigger([row.pk])

    row.refresh_from_db()
    assert row.status == Status.SUCCESS
    h1_list = exposure_lists(H1).get()
    if failed == "page":
        assert sorted(transformed(tasks)) == [h1_list.pk, exposure_lists(H2).get().pk]
    else:
        assert transformed(tasks) == [h1_list.pk]
    assert items(H1) == ONE_SNAPSHOT
    assert "Maps" in event_assets(H1)

    # Again: no new rows, and the load rows are replaced
    row_count, load_row_count = ExtractionData.objects.count(), PyStacLoadData.objects.count()
    run_pipeline_retrigger([row.pk])

    assert ExtractionData.objects.count() == row_count
    assert PyStacLoadData.objects.count() == load_row_count
    assert items(H1) == ONE_SNAPSHOT
    assert vcr.all_played


@pytest.mark.vcr
def test_retrigger_does_not_fetch_a_finished_exposure_list(tasks, vcr):
    run_historical()
    snapshot = rows(Type.EXPOSURE_DETAIL).get()
    assert snapshot.status == Status.FAILED

    # The sweeper and the pending loop retrigger a snapshot through its list
    PDCExtractionV2.retrigger(snapshot)

    snapshot.refresh_from_db()
    assert snapshot.status == Status.SUCCESS
    assert vcr.all_played


@pytest.mark.vcr
def test_sweeper_retries_failed_rows_three_times_and_retransforms_stale_lists(tasks, vcr):
    run_historical()
    failed_list, stale_list = exposure_lists(H1).get(), exposure_lists(H2).get()
    assert (failed_list.status, stale_list.status) == (Status.FAILED, Status.SUCCESS)
    # Extracted 12 hours ago, transformed 10 hours ago. The polygon of H2 was fetched again 7 hours ago.
    now = timezone.now()
    ExtractionData.objects.update(started_at=now - timedelta(hours=12), ended_at=now - timedelta(hours=12))
    Transform.objects.update(started_at=now - timedelta(hours=10))
    rows(Type.POLYGON, metadata__polygon__hazard_uuid=H2).update(ended_at=now - timedelta(hours=7))

    sweeps = []
    for _ in range(4):
        tasks.clear()
        with patch("apps.etl.tasks.get_queue_message_count", return_value=0):
            trigger_pending_extraction()
        retriggered = [args[0] for name, args, _, retries in tasks if name == EXTRACT and retries == 0]
        sweeps.append((retriggered, transformed(tasks)))

    # A failed list is transformed again with the hazard data only
    assert sweeps == [
        ([failed_list.pk], [failed_list.pk, stale_list.pk]),
        ([failed_list.pk], [failed_list.pk]),
        ([failed_list.pk], [failed_list.pk]),
        ([], []),
    ]
    failed_list.refresh_from_db()
    assert (failed_list.status, failed_list.metadata["auto_retrigger_count"]) == (Status.FAILED, 3)
    assert items(H1) == HAZARD_ONLY
    assert vcr.all_played
