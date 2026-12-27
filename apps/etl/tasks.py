import logging
from datetime import datetime, timedelta

from celery import shared_task
from django.core.management import call_command
from django.db.models import Exists, F, IntegerField, OuterRef, Q, Subquery
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from django.utils import timezone

from apps.etl.extraction.sources.gdacs.extract import GdacsExtraction
from apps.etl.extraction.sources.pdc.extract import PDCExtractionMetaDataType, PDCExtractionV2
from apps.etl.extraction.sources.usgs.extract import USGSExtraction
from apps.etl.models import ExtractionData, Transform
from apps.etl.mutations import source_extraction_map
from apps.etl.transform.sources.pdc import PDCTransformHandler
from main.cache import CeleryLock
from main.celery import CeleryQueue, app
from main.configs import etl_config
from main.cronjobs import TimeConstants

logger = logging.getLogger(__name__)


@shared_task
def load_data():
    """Load the data to STAC eoAPI server"""
    with CeleryLock.redis_lock(CeleryLock.Key.LOAD_TO_STAC, lock_expire=TimeConstants.SECONDS_IN_THREE_HOURS) as acquired:
        if not acquired:
            logger.warning("Load to STAC server already running")
            return

        call_command("load_data_to_stac")


@shared_task
def trigger_pending_extraction() -> None:
    """Trigger pending extractions"""
    logger.info("Trigger pending extraction in process")

    two_weeks_ago = datetime.today() - timedelta(days=14)
    # Historical PDC rows are retried by sweep_failed_historical_pdc_rows
    pending_extraction_objects = ExtractionData.objects.filter(
        status=ExtractionData.Status.PENDING, created_at__date__lte=two_weeks_ago
    ).exclude(source=ExtractionData.Source.PDC, metadata__contains={"is_historical": True})[:500]

    for obj in pending_extraction_objects:
        if obj.status == ExtractionData.Status.SUCCESS:
            continue
        extraction_class = source_extraction_map[obj.source]
        if extraction_class in [GdacsExtraction, USGSExtraction, PDCExtractionV2]:  # nested extraction
            extraction_class.retrigger(obj)
        else:
            extraction_class.task.delay(obj.id)

    # NOTE: ON_RETRY and IN_PROGRESS rows can be waiting legitimately behind a backlog, so only sweep an empty queue
    now = timezone.now()
    for queue, sweep in [
        (CeleryQueue.PDC_HISTORICAL_EXTRACTION, sweep_failed_historical_pdc_rows),
        (CeleryQueue.PDC_HISTORICAL_TRANSFORM, sweep_stale_historical_pdc_transforms),
    ]:
        try:
            if get_queue_message_count(queue) == 0:
                sweep(now)
        except Exception:
            logger.exception("Historical PDC sweep failed", extra={"queue": queue})


# A row that still fails after 3 automatic tries has a lasting problem (eg: PDC down for hours, a bad record): it
# waits for a person instead of costing PDC requests on every sweep
PDC_SWEEP_MAX_AUTO_RETRIGGERS = 3
# Longer than a task normally runs or waits for its retries, so a row this old is stuck, not slow
PDC_SWEEP_STUCK_AFTER = timedelta(hours=6)


def get_queue_message_count(queue: str) -> int:
    """Messages ready in the queue (not the ones a worker holds)"""
    with app.connection_for_write() as conn:
        try:
            return conn.default_channel.queue_declare(queue=queue, passive=True).message_count
        except conn.channel_errors:  # The queue isn't declared yet. Other errors (eg: broker unreachable) skip the sweep
            return 0


def _historical_pdc_rows(counter: str):
    # Rows created before the counter existed don't have the key
    under_retrigger_cap = Q(**{f"metadata__{counter}__lt": PDC_SWEEP_MAX_AUTO_RETRIGGERS}) | ~Q(metadata__has_key=counter)
    return ExtractionData.objects.filter(
        under_retrigger_cap,
        source=ExtractionData.Source.PDC,
        metadata__contains={"is_historical": True},
    )


def _count_auto_retrigger(rows: list[ExtractionData], counter: str):
    for row in rows:
        row.metadata[counter] = row.metadata.get(counter, 0) + 1
        row.save(update_fields=["metadata"])


def sweep_failed_historical_pdc_rows(now: datetime):
    """Retrigger failed (or stuck) historical PDC rows, at most PDC_SWEEP_MAX_AUTO_RETRIGGERS times each"""
    cutoff = now - PDC_SWEEP_STUCK_AFTER
    rows = (
        _historical_pdc_rows("auto_retrigger_count")
        .filter(
            Q(status=ExtractionData.Status.FAILED)
            | Q(status=ExtractionData.Status.PENDING, created_at__lt=cutoff)
            | Q(status=ExtractionData.Status.ON_RETRY, ended_at__lt=cutoff)
            | Q(status=ExtractionData.Status.IN_PROGRESS, started_at__lt=cutoff)
        )
        .order_by("id")
    )
    # Pages go alone: a page re-run also re-runs its unfinished polygons and exposure lists
    pages = rows.filter(metadata__type=PDCExtractionMetaDataType.HAZARD)
    if pages.exists():
        rows = pages

    # Group by page or exposure list (a polygon goes with its exposure list), so that each one is queued once
    targets: dict[int, list[ExtractionData]] = {}
    # Up to 25 rows per target: the failed snapshots of one exposure list are many rows but one target
    for row in rows[: etl_config.PDC_SWEEP_LIMIT * 25]:
        if row.metadata["type"] in [PDCExtractionMetaDataType.HAZARD, PDCExtractionMetaDataType.EXPOSURE_LIST]:
            target_id = row.pk
        elif row.metadata["type"] == PDCExtractionMetaDataType.POLYGON:
            target_id = row.metadata["polygon"]["exposure_obj_id"]
        else:
            target_id = row.parent_id
        if target_id not in targets and len(targets) >= etl_config.PDC_SWEEP_LIMIT:
            continue
        targets.setdefault(target_id, []).append(row)

    for target_rows in targets.values():
        _count_auto_retrigger(target_rows, "auto_retrigger_count")
        # A polygon runs alone: retrigger() would re-run its page, which skips a polygon whose exposure list is
        # extracted. sweep_stale_historical_pdc_transforms transforms the exposure list again once the polygon is in.
        polygons = [row for row in target_rows if row.metadata["type"] == PDCExtractionMetaDataType.POLYGON]
        for polygon in polygons:
            PDCExtractionV2.task.apply_async(args=(polygon.pk,), queue=PDCExtractionV2.get_queue(polygon))
        other_rows = [row for row in target_rows if row not in polygons]
        if other_rows:
            PDCExtractionV2.retrigger(other_rows[0])


def sweep_stale_historical_pdc_transforms(now: datetime):
    """
    Transform historical exposure lists that have no transform, whose transform FAILED or is stuck IN_PROGRESS, or
    whose data is newer than their transform: a row of the hazard (page, polygon, list or snapshot) extracted after
    the transform started.
    """
    last_transform = Transform.objects.filter(extraction=OuterRef("pk")).order_by("-started_at")

    def extracted_after_transform(**filters):
        return Exists(
            ExtractionData.objects.filter(
                status=ExtractionData.Status.SUCCESS, ended_at__gt=OuterRef("transform_started_at"), **filters
            )
        )

    exposure_lists = (
        _historical_pdc_rows("auto_retransform_count")
        .filter(
            metadata__type=PDCExtractionMetaDataType.EXPOSURE_LIST,
            status__in=[ExtractionData.Status.SUCCESS, ExtractionData.Status.FAILED],
            ended_at__lt=now - PDC_SWEEP_STUCK_AFTER,
            created_at__gte=now - timedelta(days=etl_config.PDC_SWEEP_LOOKBACK_DAYS),
        )
        # Snapshots still being extracted are transformed by their own chord
        .exclude(
            Exists(
                ExtractionData.objects.filter(
                    parent=OuterRef("pk"),
                    status__in=[
                        ExtractionData.Status.PENDING,
                        ExtractionData.Status.IN_PROGRESS,
                        ExtractionData.Status.ON_RETRY,
                    ],
                )
            )
        )
        .annotate(
            transform_started_at=Subquery(last_transform.values("started_at")[:1]),
            transform_status=Subquery(last_transform.values("status")[:1]),
            geo_obj_id=Cast(KT("metadata__exposure_list__geo_obj_id"), IntegerField()),
        )
        .filter(
            Q(transform_started_at__isnull=True)
            | Q(transform_status=Transform.Status.FAILED)
            | Q(transform_status=Transform.Status.IN_PROGRESS, transform_started_at__lt=now - PDC_SWEEP_STUCK_AFTER)
            | Q(status=ExtractionData.Status.SUCCESS, ended_at__gt=F("transform_started_at"))
            | extracted_after_transform(pk=OuterRef("parent_id"))
            | extracted_after_transform(pk=OuterRef("geo_obj_id"))
            | extracted_after_transform(parent=OuterRef("pk"))
        )
        .order_by("id")[: etl_config.PDC_SWEEP_LIMIT]
    )
    for exposure_list in exposure_lists:
        _count_auto_retrigger([exposure_list], "auto_retransform_count")
        PDCTransformHandler.task.apply_async((exposure_list.pk,), queue=PDCTransformHandler.get_queue(exposure_list))


@shared_task
def celery_queue_uptime_check(queue: str):
    """Check the availability of the Queue"""
    logger.info("Celery Queue %s is consuming tasks.", queue)
