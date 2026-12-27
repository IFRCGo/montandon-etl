import json
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests

from apps.etl.etl_tasks.pdc import (
    HAZARD_TYPE_MAP,
    extract_and_transform_historical_pdc_data,
    extract_and_transform_pdc_latest_data,
)
from apps.etl.extraction.sources.pdc.extract import PDCExtractionV2
from apps.etl.models import ExtractionData
from main.configs import etl_config

SCHEDULED_END = datetime(2026, 12, 20)


def _to_ms(value: datetime) -> str:
    return str(int(value.timestamp() * 1000))


def _run(func, **kwargs) -> list[ExtractionData]:
    """Run the given import without queueing the tasks and return the created page-1 HAZARD rows."""
    existing_ids = list(ExtractionData.objects.values_list("id", flat=True))
    with patch.object(PDCExtractionV2.task, "apply_async"), patch.object(PDCExtractionV2.task, "delay"):
        func(**kwargs)
    rows = list(ExtractionData.objects.exclude(id__in=existing_ids))
    assert len(rows) == len(HAZARD_TYPE_MAP)
    return rows


def _mark_success(rows: list[ExtractionData]):
    ExtractionData.objects.filter(id__in=[row.pk for row in rows]).update(status=ExtractionData.Status.SUCCESS)


def _run_historical(end_date: date):
    _mark_success(_run(extract_and_transform_historical_pdc_data, start_date=date(2026, 1, 1), end_date=end_date))


def _run_scheduled(end: datetime, with_flag: bool = True):
    rows = _run(extract_and_transform_pdc_latest_data)
    for row in rows:
        for restriction in row.metadata["hazard"]["restrictions"][0]:
            if restriction["searchType"] == "LESS_THAN":
                restriction["createDate"] = _to_ms(end)
        if not with_flag:
            # Rows created before the flag was introduced
            row.metadata.pop("is_historical")
        row.save(update_fields=["metadata"])
    _mark_success(rows)


def _get_cron_start_dates() -> set[str]:
    return {
        restriction["createDate"]
        for row in _run(extract_and_transform_pdc_latest_data)
        for restriction in row.metadata["hazard"]["restrictions"][0]
        if restriction["searchType"] == "GREATER_THAN"
    }


@pytest.mark.django_db
@pytest.mark.parametrize("with_flag", [True, False])
@pytest.mark.parametrize("historical_end", [date(2026, 6, 1), date.today() + timedelta(days=30)])
def test_newer_historical_run_does_not_move_cron_start(with_flag, historical_end):
    _run_scheduled(SCHEDULED_END, with_flag=with_flag)
    _run_historical(historical_end)

    assert _get_cron_start_dates() == {_to_ms(SCHEDULED_END)}


@pytest.mark.django_db
def test_only_historical_rows_falls_back_to_default_start_date():
    _run_historical(date(2026, 6, 1))

    default_start = datetime.strptime(str(etl_config.PDC_START_DATE), "%Y-%m-%d")
    assert _get_cron_start_dates() == {_to_ms(default_start)}


@pytest.mark.django_db
def test_historical_flag_is_not_sent_to_pdc():
    row = _run(extract_and_transform_historical_pdc_data, start_date=date(2026, 1, 1), end_date=date(2026, 6, 1))[0]
    assert row.metadata["is_historical"] is True

    extractor = PDCExtractionV2(MagicMock(), row.pk)
    with (
        patch.object(PDCExtractionV2, "_extraction_fetch_url", return_value=False) as mock_fetch,
        pytest.raises(requests.RequestException),
    ):
        extractor.handle_type_hazard(retrigger=False, failed_int=None)

    assert set(json.loads(mock_fetch.call_args.kwargs["data"])) == {"pagination", "order", "restrictions"}
