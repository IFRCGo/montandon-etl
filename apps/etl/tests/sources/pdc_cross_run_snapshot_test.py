import pytest
from django.core.files.base import ContentFile

from apps.etl.extraction.sources.pdc.extract import (
    PDCExposurelistMetadata,
    PdcExposureMetadata,
    PDCExtractionMetadata,
    PDCExtractionMetaDataType,
    PDCExtractionV2,
)
from apps.etl.models import ExtractionData
from apps.etl.transform.sources.pdc import PDCTransformHandler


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


def _make_snapshot(exposure_list: ExtractionData, exposure_id: str, repeats: ExtractionData | None = None) -> ExtractionData:
    obj = PDCExtractionV2.init_extraction(
        metadata=PDCExtractionMetadata(
            url=f"https://example.com/exposure/{exposure_id}",
            type=PDCExtractionMetaDataType.EXPOSURE_DETAIL,
            exposure_detail=PdcExposureMetadata(exposure_id=exposure_id, hazard_uuid="uuid-1"),
        ),
        parent_extraction=exposure_list,
        add_to_queue=False,
    )
    obj.status = ExtractionData.Status.SUCCESS
    if repeats:
        obj.revision_id = repeats
        obj.source_validation_status = ExtractionData.ValidationStatus.NO_CHANGE
        obj.resp_data = repeats.resp_data
    else:
        obj.resp_data.save("snapshot.json", ContentFile(b"{}"), save=False)
    obj.save()
    return obj


@pytest.mark.django_db
@pytest.mark.parametrize("first_is_historical", [True, False])
def test_snapshot_is_only_skipped_when_repeated_in_same_exposure_list(first_is_historical, settings, tmp_path):
    settings.STORAGES = {
        **settings.STORAGES,
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": str(tmp_path)}},
    }
    first_list = _make_exposure_list(is_historical=first_is_historical)
    second_list = _make_exposure_list(is_historical=not first_is_historical)

    first_snapshot = _make_snapshot(first_list, "1")
    # Same content as the other run: new for this exposure list
    cross_run_snapshot = _make_snapshot(second_list, "1", repeats=first_snapshot)
    # Same content as the previous snapshot of the same exposure list
    _make_snapshot(second_list, "2", repeats=cross_run_snapshot)

    assert PDCTransformHandler.get_exposure_detail_extractions(first_list) == [first_snapshot]
    assert PDCTransformHandler.get_exposure_detail_extractions(second_list) == [cross_run_snapshot]
