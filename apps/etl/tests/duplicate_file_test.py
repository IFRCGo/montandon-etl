import pytest
from django.core.files.base import ContentFile

from apps.etl.extraction.sources.base.utils import hash_file_content, manage_duplicate_file_content
from apps.etl.models import ExtractionData, get_trace_id

CONTENT = b'{"id": 1}'


def _make_extraction() -> ExtractionData:
    return ExtractionData.objects.create(
        source=ExtractionData.Source.PDC, url="https://example.com", attempt_no=0, trace_id=get_trace_id(None)
    )


def _store(extraction: ExtractionData):
    manage_duplicate_file_content(
        source=extraction.source,
        hash_content=hash_file_content(CONTENT),
        instance=extraction,
        response_data=CONTENT,
        file_name="response.json",
    )
    extraction.refresh_from_db()


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.mark.django_db
def test_same_content_shares_the_stored_file():
    first, second = _make_extraction(), _make_extraction()
    _store(first)
    _store(second)

    assert second.resp_data.name == first.resp_data.name
    assert second.revision_id_id == first.pk
    assert second.source_validation_status == ExtractionData.ValidationStatus.NO_CHANGE


@pytest.mark.django_db
@pytest.mark.parametrize("file_name", ["deleted.json", ""])
def test_same_content_is_stored_when_the_duplicate_has_no_file(file_name):
    first, second = _make_extraction(), _make_extraction()
    first.resp_data.save("response.json", ContentFile(CONTENT))
    ExtractionData.objects.filter(pk=first.pk).update(file_hash=hash_file_content(CONTENT), resp_data=file_name)

    _store(second)

    assert second.resp_data.read() == CONTENT
    assert second.revision_id_id is None
