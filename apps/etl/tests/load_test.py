from unittest.mock import MagicMock, patch

import pytest

from apps.etl.extraction.sources.pdc.extract import (
    PDCExposurelistMetadata,
    PDCExtractionMetadata,
    PDCExtractionMetaDataType,
    PDCExtractionV2,
)
from apps.etl.load.sources.base import load_data
from apps.etl.models import PyStacLoadData, Transform
from apps.etl.transform.sources.handler import BaseTransformerHandler
from main.configs import etl_config

LOAD_MODULE = "apps.etl.load.sources.base"


def _make_transform(is_historical: bool) -> Transform:
    extraction = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url="https://example.com/exposure",
            type=PDCExtractionMetaDataType.EXPOSURE_LIST,
            is_historical=is_historical,
            exposure_list=PDCExposurelistMetadata(hazard_uuid="uuid-1", hazard_id=1, geo_obj_id=None),
        ),
        add_to_queue=False,
    )
    return Transform.objects.create(extraction=extraction, trace_id=extraction.trace_id)


def _make_load_row(is_historical: bool) -> PyStacLoadData:
    transform = _make_transform(is_historical)
    return PyStacLoadData.objects.create(
        transform_id=transform,
        trace_id=transform.trace_id,
        collection_id="pdc-events",
        item_type=PyStacLoadData.ItemType.EVENT,
        is_historical=is_historical,
    )


def _load(**kwargs) -> list[int]:
    with (
        patch.object(etl_config, "EOAPI_STAC_API_INTERNAL", "http://eoapi"),
        patch(f"{LOAD_MODULE}.load_collections", return_value=["pdc-events"]),
        patch(f"{LOAD_MODULE}.send_post_request_to_stac_api") as mock_send,
    ):
        load_data(**kwargs)
    return [call.kwargs["py_stac_obj"].pk for call in mock_send.call_args_list]


@pytest.mark.django_db
@pytest.mark.parametrize("is_historical", [True, False])
def test_load_rows_of_historical_extraction_are_held(is_historical):
    transform = _make_transform(is_historical)
    item = MagicMock(collection_id="pdc-events")
    item.to_dict.return_value = {
        "id": "item-1",
        "properties": {"datetime": "2026-01-01T00:00:00Z", "monty:country_codes": ["NPL"]},
    }

    BaseTransformerHandler.load_stac_item_to_queue(transform, [item])

    assert list(PyStacLoadData.objects.values_list("is_historical", flat=True)) == [is_historical]


@pytest.mark.django_db
def test_load_data_skips_held_rows():
    held = _make_load_row(is_historical=True)
    live = _make_load_row(is_historical=False)

    assert _load() == [live.pk]
    held.refresh_from_db()
    assert held.status == PyStacLoadData.Status.PENDING


@pytest.mark.django_db
def test_load_data_can_push_held_rows():
    held = [_make_load_row(is_historical=True) for _ in range(2)]
    _make_load_row(is_historical=False)

    assert _load(load_filters={"is_historical": True}) == [row.pk for row in held]
