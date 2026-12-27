import json
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from apps.etl.etl_tasks.pdc import extract_and_transform_historical_pdc_data, extract_and_transform_pdc_latest_data
from apps.etl.extraction.sources.base.handler import BaseExtractionV2
from apps.etl.extraction.sources.pdc.extract import (
    Pagination,
    PDCExtractionMetadata,
    PDCExtractionMetaDataType,
    PDCExtractionV2,
    PdcHazardInputMetadata,
)
from apps.etl.models import ExtractionData

EXTRACT_MODULE = "apps.etl.extraction.sources.pdc.extract"
ORDER = {"orderlist": {"createDate": "ASC", "hazardId": "ASC"}}
FULL_PAGE = [{"uuid": f"uuid-{i}", "hazard_ID": i} for i in range(100)]


def _make_page(page: int, prev_hazard_page_obj_id: int | None = None) -> ExtractionData:
    return PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url="https://example.com/search_hazard",
            type=PDCExtractionMetaDataType.HAZARD,
            hazard=PdcHazardInputMetadata(
                pagination=Pagination(page=page, pagesize=100),
                restrictions=[],
                prev_hazard_page_obj_id=prev_hazard_page_obj_id,
            ),
        ),
        add_to_queue=False,
    )


def _run_page(page: ExtractionData, hazards: list[dict]) -> MagicMock:
    response = MagicMock(status_code=200, content=json.dumps(hazards).encode(), headers={})
    with (
        patch("requests.post", return_value=response) as mock_post,
        patch(f"{EXTRACT_MODULE}.chord"),
        patch.object(PDCExtractionV2.task, "apply_async"),
    ):
        PDCExtractionV2(MagicMock(), page.pk).handle_type_hazard(retrigger=False, failed_int=None)
    return mock_post


def _next_pages(page: ExtractionData) -> list[ExtractionData]:
    return list(
        ExtractionData.objects.filter(
            metadata__type=PDCExtractionMetaDataType.HAZARD,
            metadata__hazard__prev_hazard_page_obj_id=page.pk,
        )
    )


@pytest.mark.django_db
def test_rerun_of_full_page_reuses_its_next_page():
    page_1 = _make_page(1)
    page_1.mark_as_ended(ExtractionData.Status.FAILED)
    page_2 = _make_page(2, prev_hazard_page_obj_id=page_1.pk)
    page_2.mark_as_ended(ExtractionData.Status.SUCCESS)

    _run_page(page_1, FULL_PAGE)

    assert _next_pages(page_1) == [page_2]


@pytest.mark.django_db
def test_next_page_of_another_page_is_not_reused():
    page_1 = _make_page(1)
    # Created after page_1, so only the prev_hazard_page_obj_id filter keeps it out
    other_page = _make_page(1)
    _make_page(2, prev_hazard_page_obj_id=other_page.pk)

    _run_page(page_1, FULL_PAGE)

    (next_page,) = _next_pages(page_1)
    assert next_page.metadata["hazard"]["pagination"]["page"] == 2


def _sent_order(mock_post: MagicMock) -> dict:
    order = json.loads(mock_post.call_args.kwargs["data"])["order"]
    assert list(order["orderlist"]) == ["createDate", "hazardId"]
    return order


@pytest.mark.django_db
@pytest.mark.parametrize(
    "start_import",
    [
        extract_and_transform_pdc_latest_data,
        lambda: extract_and_transform_historical_pdc_data(start_date=date(2026, 1, 1), end_date=date(2026, 2, 1)),
    ],
    ids=["cron", "historical"],
)
def test_first_page_request_sends_fixed_order(start_import):
    with patch.object(PDCExtractionV2.task, "apply_async"):
        start_import()
    page_1 = ExtractionData.objects.filter(metadata__type=PDCExtractionMetaDataType.HAZARD).first()

    assert _sent_order(_run_page(page_1, [])) == ORDER


@pytest.mark.django_db
def test_next_page_request_sends_fixed_order():
    page_1 = _make_page(1)
    _run_page(page_1, FULL_PAGE)
    (page_2,) = _next_pages(page_1)

    assert _sent_order(_run_page(page_2, [])) == ORDER


def _handle_last_try(page: ExtractionData, status_code: int, content: bytes):
    """Runs the page on its last try, so a request error ends it FAILED instead of retrying"""
    response = MagicMock(status_code=status_code, content=content, headers={})
    celery_task = MagicMock(request=MagicMock(retries=BaseExtractionV2.MAX_RETRY_LIMIT))
    with (
        patch("requests.post", return_value=response),
        patch(f"{EXTRACT_MODULE}.chord") as mock_chord,
        patch.object(PDCExtractionV2.task, "apply_async") as mock_next_page,
    ):
        PDCExtractionV2(celery_task, page.pk).handle()
    page.refresh_from_db()
    return mock_chord, mock_next_page


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status_code, content",
    [(200, b""), (206, json.dumps(FULL_PAGE).encode())],
    ids=["empty_body", "other_2xx"],
)
def test_page_without_stored_data_fails(status_code, content):
    page = _make_page(1)

    mock_chord, mock_next_page = _handle_last_try(page, status_code, content)

    assert page.status == ExtractionData.Status.FAILED
    mock_chord.assert_not_called()
    mock_next_page.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("status_code, content", [(200, b"[]"), (204, b"")], ids=["empty_list", "no_content"])
def test_page_without_hazards_succeeds(status_code, content):
    page = _make_page(1)

    mock_chord, _ = _handle_last_try(page, status_code, content)

    assert page.status == ExtractionData.Status.SUCCESS
    assert _next_pages(page) == []
    mock_chord.assert_not_called()
