import json
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from apps.etl.etl_tasks.pdc import extract_and_transform_historical_pdc_data, extract_and_transform_pdc_latest_data
from apps.etl.extraction.sources.pdc.extract import (
    PDCExposureBatchTask,
    PDCExposurelistMetadata,
    PDCExtractionMetadata,
    PDCExtractionMetaDataType,
    PDCExtractionV2,
)
from apps.etl.models import ExtractionData
from apps.etl.mutations import run_pipeline_retrigger
from main.celery import CeleryQueue

CASES = [(True, CeleryQueue.PDC_HISTORICAL_EXTRACTION), (False, CeleryQueue.PDC_EXTRACTION)]


def _make_exposure_list(is_historical: bool) -> ExtractionData:
    return PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url="https://example.com/exposure",
            type=PDCExtractionMetaDataType.EXPOSURE_LIST,
            is_historical=is_historical,
            exposure_list=PDCExposurelistMetadata(hazard_uuid="uuid-1", hazard_id=1, geo_obj_id=None),
        ),
        add_to_queue=False,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("is_historical, queue", CASES)
def test_runs_start_in_their_own_queue(is_historical, queue):
    with patch.object(PDCExtractionV2.task, "apply_async") as mock_apply:
        if is_historical:
            extract_and_transform_historical_pdc_data(start_date=date(2000, 1, 1), end_date=date(2001, 1, 1))
        else:
            extract_and_transform_pdc_latest_data()

    assert {call.kwargs["queue"] for call in mock_apply.call_args_list} == {queue}


@pytest.mark.django_db
@pytest.mark.parametrize("queue", [queue for _, queue in CASES])
def test_next_page_and_batches_stay_in_the_current_queue(queue):
    celery_task = MagicMock()
    celery_task.request.delivery_info = {"routing_key": queue}
    is_historical = queue == CeleryQueue.PDC_HISTORICAL_EXTRACTION

    with patch.object(PDCExtractionV2.task, "apply_async") as mock_apply:
        extract_and_transform_historical_pdc_data(start_date=date(2000, 1, 1), end_date=date(2001, 1, 1))
        page = ExtractionData.objects.earliest("id")
        mock_apply.reset_mock()

        response = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        response.content = json.dumps([{"uuid": f"uuid-{i}", "hazard_ID": i} for i in range(100)]).encode()
        with (
            patch("requests.post", return_value=response),
            patch("apps.etl.extraction.sources.pdc.extract.time.sleep"),
            patch("apps.etl.extraction.sources.pdc.extract.chord") as mock_chord,
        ):
            PDCExtractionV2(celery_task, page.pk).handle()
    assert mock_apply.call_args.kwargs["queue"] == queue
    assert {sig.options["queue"] for sig in mock_chord.call_args.args[0]} == {queue}

    exposure_list = _make_exposure_list(is_historical)
    with (
        patch("requests.get", return_value=MagicMock(status_code=200, content=b'["1"]', headers={})),
        patch("apps.etl.extraction.sources.pdc.extract.time.sleep"),
        patch("apps.etl.extraction.sources.pdc.extract.chord") as mock_chord,
    ):
        PDCExtractionV2(celery_task, exposure_list.pk).handle()
    batches = mock_chord.call_args.args[0]
    assert [(sig.task, sig.options["queue"]) for sig in batches] == [(PDCExposureBatchTask.task.name, queue)]


@pytest.mark.django_db
@pytest.mark.parametrize("is_historical, queue", CASES)
def test_retrigger_uses_the_queue_of_the_run(is_historical, queue):
    exposure_list = _make_exposure_list(is_historical)

    with patch.object(PDCExtractionV2.task, "apply_async") as mock_apply:
        PDCExtractionV2.retrigger(exposure_list)
    assert mock_apply.call_args.kwargs["queue"] == queue

    with (
        patch("apps.etl.mutations.chord"),
        patch("apps.etl.mutations.chain"),
        patch("apps.etl.mutations.group") as mock_group,
    ):
        run_pipeline_retrigger([exposure_list.pk])
    signatures = [sig for call in mock_group.call_args_list for sig in call.args[0]]
    assert [sig.options["queue"] for sig in signatures] == [queue]
