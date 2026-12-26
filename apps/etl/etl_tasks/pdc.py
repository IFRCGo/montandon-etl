import logging
from datetime import date, datetime, timedelta

from celery import shared_task
from django.db import transaction

from apps.etl.extraction.sources.pdc.extract import (
    HAZARD_TYPE_MAP,
    Pagination,
    PDCExtractionMetadata,
    PDCExtractionMetaDataType,
    PDCExtractionV2,
    PdcHazardInputMetadata,
    Restriction,
)
from apps.etl.models import ExtractionData
from main.configs import etl_config
from main.logging import log_extra

logger = logging.getLogger(__name__)

PDC_CRON_END_MARGIN = timedelta(minutes=15)


def start_hazard_extractions(start_ms: int, end_ms: int, is_historical: bool = False):
    """
    Search every hazard type for createDate in [start_ms, end_ms).

    The first page of every type is saved before any is queued: the next cron run starts where the latest successful
    page of any type ends, so a type without a row would lose its window without a trace.
    """
    with transaction.atomic():
        extractions = [
            PDCExtractionV2.init_extraction(
                metadata=PDCExtractionMetadata(
                    hazard=PdcHazardInputMetadata(
                        pagination=Pagination(page=1, pagesize=100),
                        restrictions=[
                            [
                                # PDC's GREATER_THAN and LESS_THAN are strict (checked on the API, no public docs):
                                # start - 1 includes the start
                                Restriction(searchType="GREATER_THAN", createDate=str(start_ms - 1)),
                                Restriction(searchType="EQUALS", typeId=hazard_type),  # type: ignore
                                Restriction(searchType="LESS_THAN", createDate=str(end_ms)),
                                Restriction(searchType="EQUALS", categoryId="EVENT"),
                            ]
                        ],
                    ),
                    url=f"{etl_config.PDC_SENTRY_BASE_URL}/hp_srv/services/hazards/t/json/search_hazard",
                    type=PDCExtractionMetaDataType.HAZARD,
                    is_historical=is_historical,
                ),
                add_to_queue=False,
            )
            for hazard_type in HAZARD_TYPE_MAP
        ]

    not_queued = []
    for extraction in extractions:
        try:
            PDCExtractionV2.task.apply_async([extraction.pk], queue=PDCExtractionV2.get_queue(extraction))
        except Exception:
            logger.exception("Failed to queue a PDC hazard page", extra=log_extra({"extraction": extraction.pk}))
            not_queued.append(extraction.pk)
    if not_queued:
        raise RuntimeError(
            f"{len(not_queued)} of {len(extractions)} PDC hazard pages are saved but not queued: {not_queued}. "
            "Don't start this import again: they are PENDING and trigger_pending_extraction queues them later."
        )


def get_pdc_cron_anchor_ms() -> int | None:
    """The end (LESS_THAN, in ms) of the latest cron run, where the next cron run starts"""
    pdc_latest_extraction = (
        ExtractionData.objects.filter(
            source=ExtractionData.Source.PDC,
            status=ExtractionData.Status.SUCCESS,
            metadata__type=PDCExtractionMetaDataType.HAZARD,
            metadata__hazard__pagination__page=1,
        )
        # Skip historical backfills. Rows without the flag (older cron runs) are kept;
        # exclude(metadata__is_historical=True) would drop them (SQL NULL).
        .exclude(metadata__contains={"is_historical": True})
        .only("id", "metadata")
        .order_by("-created_at")
        .first()
    )

    if not pdc_latest_extraction:
        return None
    # The row's created_at drifts from the actual query window (pagination/queue delays),
    # so read the window's own LESS_THAN bound instead of the row's insert time.
    less_than = next(
        restriction["createDate"]
        for group in pdc_latest_extraction.metadata["hazard"]["restrictions"]
        for restriction in group
        if restriction["searchType"] == "LESS_THAN"
    )
    return int(less_than)


@shared_task
def extract_and_transform_pdc_latest_data():
    start_ms = get_pdc_cron_anchor_ms()
    if start_ms is None:
        start_ms = int(datetime.strptime(str(etl_config.PDC_START_DATE), "%Y-%m-%d").timestamp() * 1000)

    # PDC can save a hazard with a createDate a few seconds in the past. Without a margin, a hazard saved
    # just after a run falls in a window already searched, and the next run starts after it.
    # TODO: inspect again with more data; the margin is based on one case 4 s in the past
    end_date = datetime.now() - PDC_CRON_END_MARGIN

    start_hazard_extractions(start_ms, int(end_date.timestamp() * 1000))


def extract_and_transform_historical_pdc_data(
    start_date: date,
    end_date: date | None = None,
    end_ms: int | None = None,
):
    """The window is [start_date, end_date). end_ms (exclusive, in ms) replaces end_date"""
    start_ms = int(datetime.strptime(str(start_date), "%Y-%m-%d").timestamp() * 1000)
    if end_ms is None:
        end_ms = int(datetime.strptime(str(end_date), "%Y-%m-%d").timestamp() * 1000)

    start_hazard_extractions(start_ms, end_ms, is_historical=True)
