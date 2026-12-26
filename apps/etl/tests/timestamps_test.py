from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from apps.etl.extraction.sources.glide.extract import GlideExtraction
from apps.etl.models import ExtractionData, Transform, get_trace_id
from apps.etl.mutations import run_pipeline_retrigger, run_transform_retrigger
from apps.etl.transform.sources.glide import GlideTransformHandler


def create_extraction(**kwargs) -> ExtractionData:
    return ExtractionData.objects.create(
        source=ExtractionData.Source.GLIDE,
        url="https://example.org/glide",
        trace_id=get_trace_id(None),
        attempt_no=0,
        resp_code=0,
        **kwargs,
    )


class RetryTimestampsTest(TestCase):
    def setUp(self):
        self.earlier = timezone.now() - timedelta(hours=1)

    def test_new_attempt_clears_previous_end(self):
        extraction = create_extraction(
            status=ExtractionData.Status.ON_RETRY,
            started_at=self.earlier,
            ended_at=self.earlier + timedelta(seconds=5),
        )
        extraction.mark_as_started()
        extraction.refresh_from_db()
        self.assertEqual(extraction.status, ExtractionData.Status.IN_PROGRESS)
        self.assertGreater(extraction.started_at, self.earlier)
        self.assertIsNone(extraction.ended_at)

    def test_pipeline_retrigger_clears_timestamps(self):
        extraction = create_extraction(
            status=ExtractionData.Status.FAILED,
            started_at=self.earlier,
            ended_at=self.earlier + timedelta(seconds=5),
        )
        with mock.patch.object(GlideExtraction.task, "delay") as delay:
            run_pipeline_retrigger([extraction.id])
        delay.assert_called_once_with(extraction.id)
        extraction.refresh_from_db()
        self.assertEqual(extraction.status, ExtractionData.Status.PENDING)
        self.assertIsNone(extraction.started_at)
        self.assertIsNone(extraction.ended_at)

    def test_transform_retrigger_clears_timestamps(self):
        extraction = create_extraction(status=ExtractionData.Status.SUCCESS)
        transform = Transform.objects.create(
            extraction=extraction,
            trace_id=extraction.trace_id,
            status=Transform.Status.FAILED,
            started_at=self.earlier,
            ended_at=self.earlier + timedelta(seconds=5),
        )
        with mock.patch.object(GlideTransformHandler.task, "delay") as delay:
            run_transform_retrigger([transform.id])
        delay.assert_called_once_with(extraction.id)
        transform.refresh_from_db()
        self.assertEqual(transform.status, Transform.Status.PENDING)
        self.assertIsNone(transform.started_at)
        self.assertIsNone(transform.ended_at)
