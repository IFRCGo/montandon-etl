import logging
from typing import cast

from django.core.management.base import BaseCommand

from apps.etl.extraction.sources.charter.extract import (
    ERRORED_ACTIVATION_IDS,
    ERRORED_CALIBRATION_IDS,
    CharterExtraction,
    CharterExtractionMetadata,
    CharterExtractionMetadataType,
)
from apps.etl.models import ExtractionData
from main.configs import etl_config
from utils.celery import RetryableTask

logger = logging.getLogger(__name__)


class _StubCeleryTask:
    """Minimal stand-in for a bound Celery task when running extraction in-process.

    retries=999 ensures all error-handling branches that check ``retries >= limit``
    immediately mark the extraction as FAILED instead of trying to schedule a retry.
    """

    class request:
        retries = 999
        delivery_info: dict = {}

    @staticmethod
    def retry(exc, **_):
        raise exc

    @staticmethod
    def exponential_backoff_with_jitter(*_, **__):
        return 0


_STUB_TASK = _StubCeleryTask()


class _SyncCharterExtraction(CharterExtraction):
    """Runs the full extraction tree synchronously and skips the transform dispatch."""

    def _dispatch_transform(self, tasks, activation_extraction_id):
        for task_sig in tasks:
            try:
                task_sig.apply()
            except Exception:
                logger.warning(
                    "Child extraction failed for activation extraction %s",
                    activation_extraction_id,
                    exc_info=True,
                )


class Command(BaseCommand):
    help = "Extract data for errored Charter activation IDs and return those ready for transform"

    def handle(self, *args, **options):
        T = CharterExtractionMetadataType
        all_errored_ids = sorted(ERRORED_ACTIVATION_IDS | ERRORED_CALIBRATION_IDS)

        self.stdout.write(f"Extracting {len(all_errored_ids)} errored activation IDs...")

        for activation_id in all_errored_ids:
            self.stdout.write(f"  act-{activation_id}...")
            try:
                extraction = _SyncCharterExtraction.init_extraction(
                    metadata=CharterExtractionMetadata(
                        url=f"s3://{etl_config.CHARTER_S3_BUCKET_NAME}/activations/act-{activation_id}/act-{activation_id}.json",
                        type=T.ACTIVATION,
                        activation_id=activation_id,
                    ),
                    add_to_queue=False,
                )
                _SyncCharterExtraction(cast(RetryableTask, _STUB_TASK), extraction.pk).handle()
            except Exception:
                logger.warning("Extraction failed for act-%s", activation_id, exc_info=True)

        ready_ids = []
        for activation_id in all_errored_ids:
            activation_ext = (
                ExtractionData.objects.filter(
                    source=ExtractionData.Source.DISASTERCHARTER,
                    status=ExtractionData.Status.SUCCESS,
                    metadata__type=T.ACTIVATION,
                    metadata__activation_id=activation_id,
                )
                .order_by("-id")
                .first()
            )
            if activation_ext is None:
                continue

            has_incomplete_children = (
                ExtractionData.objects.filter(
                    parent=activation_ext,
                    metadata__type__in=[T.AREA, T.VAPS, T.CALIBRATED_DATASET],
                )
                .exclude(status=ExtractionData.Status.SUCCESS)
                .exists()
            )
            if has_incomplete_children:
                continue

            ready_ids.append(activation_id)

        if ready_ids:
            self.stdout.write(self.style.SUCCESS(f"\nReady for transform ({len(ready_ids)} activation IDs):"))
            for act_id in ready_ids:
                self.stdout.write(str(act_id))
        else:
            self.stdout.write(self.style.WARNING("No errored activation IDs are ready for transform"))
