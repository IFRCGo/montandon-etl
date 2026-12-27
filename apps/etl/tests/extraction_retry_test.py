from unittest import mock

import requests
from celery.canvas import Signature
from celery.exceptions import Retry
from django.test import TestCase

from apps.etl.extraction.sources.glide.extract import (
    GlideExtraction,
    GlideExtractionMetadata,
    GlideExtractionMetadataType,
    GlideExtractionParamsMetadata,
)
from apps.etl.models import ExtractionData
from utils.requests import RateLimitError


class ExtractionRetryTest(TestCase):
    def setUp(self):
        params = dict.fromkeys(GlideExtractionParamsMetadata.model_fields)
        self.extraction = GlideExtraction.init_extraction(
            metadata=GlideExtractionMetadata(
                url="https://example.org/glide",
                type=GlideExtractionMetadataType.QUERY,
                params=GlideExtractionParamsMetadata(**params),
            ),
            add_to_queue=False,
        )
        self.task = GlideExtraction.task
        mock.patch.object(Signature, "apply_async").start()
        self.addCleanup(mock.patch.stopall)

    def handle_error(self, exc: Exception, retries: int, called_directly: bool = False):
        self.task.push_request(id="task-id", retries=retries, called_directly=called_directly)
        try:
            return GlideExtraction(self.task, self.extraction.pk).handle_extract_error(exc)
        finally:
            self.task.pop_request()

    def assert_status(self, status: ExtractionData.Status):
        self.extraction.refresh_from_db()
        self.assertEqual(self.extraction.status, status)

    def test_rate_limit_retries_past_celery_default(self):
        with self.assertRaises(Retry):
            self.handle_error(RateLimitError(), retries=GlideExtraction.MAX_RATE_LIMIT_RETRY_LIMIT - 1)
        self.assert_status(ExtractionData.Status.ON_RETRY)

    def test_rate_limit_fails_after_limit(self):
        self.handle_error(RateLimitError(), retries=GlideExtraction.MAX_RATE_LIMIT_RETRY_LIMIT)
        self.assert_status(ExtractionData.Status.FAILED)

    def test_request_error_fails_after_limit(self):
        with self.assertRaises(Retry):
            self.handle_error(requests.exceptions.ConnectionError(), retries=GlideExtraction.MAX_RETRY_LIMIT - 1)
        self.handle_error(requests.exceptions.ConnectionError(), retries=GlideExtraction.MAX_RETRY_LIMIT)
        self.assert_status(ExtractionData.Status.FAILED)

    def test_direct_call_marks_failed(self):
        with self.assertRaises(RateLimitError):
            self.handle_error(RateLimitError(), retries=0, called_directly=True)
        self.assert_status(ExtractionData.Status.FAILED)
