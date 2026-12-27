from unittest import mock

import requests
from django.test import TestCase

from apps.etl.extraction.sources.glide.extract import (
    GlideExtraction,
    GlideExtractionMetadata,
    GlideExtractionMetadataType,
    GlideExtractionParamsMetadata,
)
from utils.requests import RateLimitError


def fake_response(status_code: int) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = b"{}"
    return response


class RespCodeTest(TestCase):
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

    def fetch(self, response=None, error=None):
        with mock.patch("requests.get", return_value=response, side_effect=error):
            GlideExtraction(GlideExtraction.task, self.extraction.pk)._extraction_fetch_url("https://example.org/glide")

    def resp_code(self):
        self.extraction.refresh_from_db()
        return self.extraction.resp_code

    def test_new_row_has_no_status(self):
        self.assertIsNone(self.resp_code())

    def test_server_error_keeps_its_status(self):
        with self.assertRaises(requests.HTTPError):
            self.fetch(fake_response(500))
        self.assertEqual(self.resp_code(), 500)

    def test_rate_limit_keeps_its_status(self):
        with self.assertRaises(RateLimitError):
            self.fetch(fake_response(429))
        self.assertEqual(self.resp_code(), 429)

    def test_timeout_leaves_no_status(self):
        with self.assertRaises(requests.exceptions.Timeout):
            self.fetch(error=requests.exceptions.Timeout())
        self.assertIsNone(self.resp_code())

    def test_timeout_after_a_failed_attempt_leaves_no_status(self):
        with self.assertRaises(requests.HTTPError):
            self.fetch(fake_response(500))
        self.extraction.refresh_from_db()
        self.extraction.mark_as_started()
        with self.assertRaises(requests.exceptions.Timeout):
            self.fetch(error=requests.exceptions.Timeout())
        self.assertIsNone(self.resp_code())
