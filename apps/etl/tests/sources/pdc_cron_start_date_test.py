import json
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.core.management import CommandError, call_command
from django.db import DatabaseError

from apps.etl.etl_tasks.pdc import (
    HAZARD_TYPE_MAP,
    extract_and_transform_historical_pdc_data,
    extract_and_transform_pdc_latest_data,
)
from apps.etl.extraction.sources.pdc.extract import PDCExtractionV2
from apps.etl.management.commands.extract_pdc_data import Command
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

    assert _get_cron_start_dates() == {str(int(_to_ms(SCHEDULED_END)) - 1)}


@pytest.mark.django_db
def test_only_historical_rows_falls_back_to_default_start_date():
    _run_historical(date(2026, 6, 1))

    default_start = datetime.strptime(str(etl_config.PDC_START_DATE), "%Y-%m-%d")
    assert _get_cron_start_dates() == {str(int(_to_ms(default_start)) - 1)}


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


def _run_command(*args: str) -> list[ExtractionData]:
    with patch.object(Command, "confirm", return_value=True):
        return _run(lambda: call_command("extract_pdc_data", *args))


def _bound(row: ExtractionData, search_type: str) -> int:
    return int(next(r["createDate"] for r in row.metadata["hazard"]["restrictions"][0] if r["searchType"] == search_type))


@pytest.mark.django_db
def test_historical_run_ends_at_the_cron_anchor():
    # The cron sets its end to now(), so the anchor has milliseconds
    anchor = datetime(2026, 12, 20, 1, 0, 3, 123000)
    _run_scheduled(anchor)

    historical_rows = _run_command("--start-date=2026-12-01", "--end-at-cron-anchor")
    _mark_success(historical_rows)
    cron_rows = _run(extract_and_transform_pdc_latest_data)

    # The historical run takes createDate < anchor and the next cron run createDate >= anchor: no gap, no overlap
    assert {_bound(row, "LESS_THAN") for row in historical_rows} == {int(_to_ms(anchor))}
    assert {_bound(row, "GREATER_THAN") for row in cron_rows} == {int(_to_ms(anchor)) - 1}
    assert {_bound(row, "GREATER_THAN") for row in historical_rows} == {int(_to_ms(datetime(2026, 12, 1))) - 1}


@pytest.mark.django_db
def test_historical_run_still_takes_an_end_date():
    (row, *_) = _run_command("--start-date=2026-12-01", "--end-date=2026-12-20")

    assert _bound(row, "LESS_THAN") == int(_to_ms(datetime(2026, 12, 20)))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "args",
    [
        ["--end-date=2026-12-20", "--end-at-cron-anchor"],  # both
        ["--end-at-cron-anchor"],  # no cron run yet
    ],
)
def test_historical_run_end_errors(args):
    with patch.object(Command, "confirm", return_value=True), pytest.raises(CommandError):
        call_command("extract_pdc_data", "--start-date=2026-12-01", *args)


IMPORTS = [
    (extract_and_transform_pdc_latest_data, {}),
    (extract_and_transform_historical_pdc_data, {"start_date": date(2026, 1, 1), "end_date": date(2026, 2, 1)}),
]


@pytest.mark.django_db
@pytest.mark.parametrize("func, kwargs", IMPORTS)
def test_every_type_is_saved_when_the_broker_fails(func, kwargs):
    # The third type can't be queued
    results = [MagicMock(), MagicMock(), ConnectionError(), *[MagicMock()] * (len(HAZARD_TYPE_MAP) - 3)]
    with (
        patch.object(PDCExtractionV2.task, "apply_async", side_effect=results) as mock_queue,
        pytest.raises(RuntimeError, match="1 of 16"),
    ):
        func(**kwargs)

    assert mock_queue.call_count == len(HAZARD_TYPE_MAP)
    assert ExtractionData.objects.filter(status=ExtractionData.Status.PENDING).count() == len(HAZARD_TYPE_MAP)


@pytest.mark.django_db
@pytest.mark.parametrize("func, kwargs", IMPORTS)
def test_no_type_is_saved_or_queued_when_saving_fails(func, kwargs):
    real_create = ExtractionData.objects.create
    calls = []

    def fail_on_the_third(**fields):
        calls.append(fields)
        if len(calls) == 3:
            raise DatabaseError
        return real_create(**fields)

    with (
        patch.object(ExtractionData.objects, "create", side_effect=fail_on_the_third),
        patch.object(PDCExtractionV2.task, "apply_async") as mock_queue,
        pytest.raises(DatabaseError),
    ):
        func(**kwargs)

    mock_queue.assert_not_called()
    assert not ExtractionData.objects.exists()
