from unittest.mock import MagicMock, patch

import pytest
import requests

from apps.etl.extraction.sources.pdc.extract import (
    PDCExtractionMetadata,
    PDCExtractionMetaDataType,
    PDCExtractionV2,
    PdcPolygonMetadata,
)
from apps.etl.models import ExtractionData


def _make_polygon() -> ExtractionData:
    return PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url="https://example.com/get_mags?hazard_id=1",
            type=PDCExtractionMetaDataType.POLYGON,
            polygon=PdcPolygonMetadata(hazard_uuid="uuid-1", hazard_id=1, exposure_obj_id=None),
        ),
        add_to_queue=False,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("status_code", [429, 403])
def test_rate_limited_on_every_attempt_ends_failed(status_code):
    extraction = _make_polygon()
    response = MagicMock(status_code=status_code, headers={})

    # NOTE: Eager retries run right away, countdown is ignored
    with patch("requests.get", return_value=response) as mock_get:
        PDCExtractionV2.task.apply(args=(extraction.pk,))

    extraction.refresh_from_db()
    assert extraction.status == ExtractionData.Status.FAILED
    assert mock_get.call_count == PDCExtractionV2.MAX_RATE_LIMIT_RETRY_LIMIT + 1


@pytest.mark.django_db
def test_request_error_keeps_the_lower_retry_limit():
    extraction = _make_polygon()

    with patch("requests.get", side_effect=requests.exceptions.ConnectionError) as mock_get:
        PDCExtractionV2.task.apply(args=(extraction.pk,))

    extraction.refresh_from_db()
    assert extraction.status == ExtractionData.Status.FAILED
    assert mock_get.call_count == PDCExtractionV2.MAX_RETRY_LIMIT + 1


@pytest.mark.django_db
@pytest.mark.parametrize("retry_after", ["1.5", "Wed, 21 Oct 2026 07:28:00 GMT"])
def test_retry_after_that_is_not_whole_seconds_retries_with_backoff(retry_after):
    extraction = _make_polygon()
    response = MagicMock(status_code=429, headers={"Retry-After": retry_after})

    with patch("requests.get", return_value=response) as mock_get:
        PDCExtractionV2.task.apply(args=(extraction.pk,))

    extraction.refresh_from_db()
    assert extraction.status == ExtractionData.Status.FAILED
    assert mock_get.call_count == PDCExtractionV2.MAX_RATE_LIMIT_RETRY_LIMIT + 1
