import hashlib
import json
import logging
import time
import typing
from enum import Enum

import pydantic
import requests
from celery import chord, group
from celery.exceptions import Retry, SoftTimeLimitExceeded

from apps.etl.extraction.sources.base.handler import BaseExtractionV2, NoDataException
from apps.etl.models import ExtractionData, HazardType
from apps.etl.transform.sources.pdc import PDCTransformHandler
from main.celery import CeleryQueue, app
from main.configs import etl_config
from main.logging import log_extra
from utils.celery import RetryableTask

logger = logging.getLogger(__name__)


class PDCExtractionMetaDataType(str, Enum):
    POLYGON = "POLYGON"
    EXPOSURE_LIST = "EXPOSURE_LIST"
    EXPOSURE_DETAIL = "EXPOSURE_DETAIL"
    HAZARD = "HAZARD"


class PdcPolygonMetadata(pydantic.BaseModel):
    hazard_uuid: str | None
    hazard_id: int | None
    exposure_obj_id: int | None


class PdcExposureMetadata(pydantic.BaseModel):
    exposure_id: str | None = None
    hazard_uuid: str | None = None
    geojson_id: int | None = None
    prev_obj_id: int | None = None
    prev_obj_status: str | None = None


class Pagination(pydantic.BaseModel):
    page: int
    pagesize: int


class Restriction(pydantic.BaseModel):
    searchType: str
    createDate: typing.Optional[str] | None = None
    typeId: typing.Optional[str] | None = None
    categoryId: typing.Literal["EVENT", "EXCERCISE", "RESPONSE", "OTHER"] | None = None


def _is_pdc_hazard_not_found(response: requests.Response | None) -> bool:
    """PDC's own answer for a hazard without exposure data: a 404 with a JSON body
    {"status": "NOT_FOUND", "message": "Hazard uuid {...} not found."}.

    Any other 404 (eg: an HTML error page from a proxy, or from PDC's server while it restarts)
    is not from the PDC app, so it is a failure and the row is retried.
    """
    if response is None or response.status_code != 404:
        return False
    try:
        body = json.loads(response.content)
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("status") == "NOT_FOUND"


# Sent with every search page, so pages don't skip or repeat hazards. hazardId breaks ties between hazards with
# the same createDate. Not kept in the row metadata: jsonb doesn't keep the key order, which sets the sort priority.
PDC_HAZARD_ORDER = {"orderlist": {"createDate": "ASC", "hazardId": "ASC"}}


class PdcHazardInputMetadata(pydantic.BaseModel):
    pagination: Pagination
    restrictions: typing.List[typing.List[Restriction]]
    prev_hazard_page_obj_id: int | None = None


class PDCExposurelistMetadata(pydantic.BaseModel):
    hazard_uuid: str | None
    hazard_id: int | None
    geo_obj_id: int | None


class PdcHazardMetadata(pydantic.BaseModel):
    hazard_id: int | None = None


class PDCExtractionMetadata(pydantic.BaseModel):
    url: str
    type: PDCExtractionMetaDataType
    # Set for historical backfills. Used to:
    # - keep backfill rows out of the daily cron's start date (see extract_and_transform_pdc_latest_data)
    # - pause between requests. FIXME: remove the pause in future, added due to request from PDC team (delay of 5 seconds)
    is_historical: bool = False
    # Retriggers done by apps.etl.tasks.sweep_failed_historical_pdc_rows
    auto_retrigger_count: int = 0
    # Transforms done by apps.etl.tasks.sweep_stale_historical_pdc_transforms
    auto_retransform_count: int = 0
    exposure_detail: typing.Optional[PdcExposureMetadata] = None
    hazard: typing.Optional[PdcHazardInputMetadata] = None
    exposure_list: typing.Optional[PDCExposurelistMetadata] = None
    polygon: typing.Optional[PdcPolygonMetadata] = None

    @pydantic.model_validator(mode="after")
    def check_required_by_type(self) -> "PDCExtractionMetadata":
        if self.type == PDCExtractionMetaDataType.EXPOSURE_DETAIL and not self.exposure_detail:
            raise ValueError("exposure_detail is required when type is 'exposure'")
        if self.type == PDCExtractionMetaDataType.EXPOSURE_LIST and not self.exposure_list:
            raise ValueError("exposure_list is required when type is 'exposure_list'")
        if self.type == PDCExtractionMetaDataType.HAZARD and not self.hazard:
            raise ValueError("hazard is required when type is 'hazard'")
        if self.type == PDCExtractionMetaDataType.EXPOSURE_LIST and not self.exposure_list:
            raise ValueError("exposure_list is required when type is 'exposure_list'")
        if self.type == PDCExtractionMetaDataType.POLYGON and not self.polygon:
            raise ValueError("polygon is required when type is 'polygon'")
        return self


HAZARD_TYPE_MAP = {
    "AVALANCHE": HazardType.OTHER,
    "DROUGHT": HazardType.DROUGHT,
    "EARTHQUAKE": HazardType.EARTHQUAKE,
    "EXTREMETEMPERATURE": HazardType.EXTREME_TEMPERATURE,
    "FLOOD": HazardType.FLOOD,
    "HIGHWIND": HazardType.WIND,
    "LANDSLIDE": HazardType.LANDSLIDE,
    "SEVEREWEATHER": HazardType.OTHER,
    "STORM": HazardType.STORM,
    "TORNADO": HazardType.TORNADO,
    "CYCLONE": HazardType.CYCLONE,
    "TSUNAMI": HazardType.TSUNAMI,
    "VOLCANO": HazardType.VOLCANO,
    "WILDFIRE": HazardType.WILDFIRE,
    "WINTERSTORM": HazardType.OTHER,
    "BIOMEDICAL": HazardType.BIOMEDICAL,
}


class PDCExtractionV2(BaseExtractionV2[PDCExtractionMetadata]):
    """
    PDC Extraction task for PDC Sentry.
    """

    source_enum = ExtractionData.Source.PDC
    extraction_metadata_class = PDCExtractionMetadata
    DEFAULT_CELERY_QUEUE = CeleryQueue.PDC_EXTRACTION

    # Pause (in seconds) before each request in a historical backfill to avoid
    # hammering the source API. Latest/cron extractions are not throttled.
    HISTORICAL_REQUEST_DELAY = 5

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Read here because handle() marks the row IN_PROGRESS before handle_extract runs. A re-run (retrigger,
        # redelivery, sweeper) uses it to skip what is already fetched: each fetch costs a PDC request and makes a
        # newer copy of the hazard's data
        self.status_before_run = self.extraction_object.status

    @typing.override
    def _extraction_fetch_url(self, *args, **kwargs) -> bool:
        if self.extraction_metadata.is_historical:
            time.sleep(self.HISTORICAL_REQUEST_DELAY)
        return super()._extraction_fetch_url(*args, **kwargs)

    @typing.override
    def _is_expected_not_found(self, response: requests.Response) -> bool:
        is_exposure_list = self.extraction_metadata.type == PDCExtractionMetaDataType.EXPOSURE_LIST
        return is_exposure_list and _is_pdc_hazard_not_found(response)

    @classmethod
    def _get_request_headers(cls, headers: dict[str, typing.Any] | None = None) -> dict[str, str]:
        default_headers = {
            "Authorization": f"Bearer {etl_config.PDC_SENTRY_AUTHORIZATION_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36 IFRC GO",  # noqa
        }
        if headers:
            return {**default_headers, **headers}
        return default_headers

    @classmethod
    def get_queue(cls, extraction_object: ExtractionData) -> str:
        """
        Queue to start (or retrigger) the given extraction in. Historical backfills have their own queue so
        that they don't delay the daily cron. Child tasks and retries stay in the queue of the running task.
        """
        if (extraction_object.metadata or {}).get("is_historical"):
            return CeleryQueue.PDC_HISTORICAL_EXTRACTION
        return cls.DEFAULT_CELERY_QUEUE

    def _find_existing_child(self, **metadata_filters) -> ExtractionData | None:
        return ExtractionData.objects.filter(parent=self.extraction_object, **metadata_filters).order_by("-id").first()

    def handle_type_hazard(self, retrigger: bool, failed_int: int | None):
        extraction_status = self._extraction_fetch_url(
            self.extraction_metadata.url,
            data=json.dumps(
                {
                    **self.extraction_metadata.hazard.model_dump(exclude={"prev_hazard_page_obj_id"}),  # type: ignore[union-attr]
                    "order": PDC_HAZARD_ORDER,
                }
            ),
            headers=self._get_request_headers(),
            method="post",
        )
        # Raised so the row is retried and ends FAILED: a SUCCESS page without data has no hazards and no next page
        if not extraction_status:
            raise requests.RequestException(f"Hazard page returned HTTP {self.extraction_object.resp_code}")

        # 204 No Content is a page with no hazards, like a 200 with []
        if self.extraction_object.resp_code == 204:
            return

        if not self.extraction_object.resp_data:
            raise requests.RequestException("Hazard page response has no data")
        response_data = json.loads(self.extraction_object.resp_data.read())
        if response_data and len(response_data) == 100:
            next_page = self.extraction_metadata.hazard.pagination.page + 1  # type: ignore[union-attr]
            # Next pages have no parent; they point back to this page instead. A next page is always created after
            # its page, and the newest one is reused if a race made two
            next_page_extraction = (
                ExtractionData.objects.filter(
                    source=self.source_enum,
                    id__gt=self.extraction_object.id,
                    metadata__type=PDCExtractionMetaDataType.HAZARD,
                    metadata__hazard__prev_hazard_page_obj_id=self.extraction_object.id,
                )
                .order_by("-id")
                .first()
            )
            if next_page_extraction is None:
                data = self.extraction_metadata.hazard.model_copy(deep=True)  # type: ignore[union-attr]
                data.pagination.page = next_page
                data.prev_hazard_page_obj_id = self.extraction_object.id

                self.init_extraction(
                    metadata=PDCExtractionMetadata(
                        hazard=data,
                        url=self.extraction_metadata.url,
                        type=PDCExtractionMetaDataType.HAZARD,
                        is_historical=self.extraction_metadata.is_historical,
                    ),
                    queue_name=self.celery_queue,
                )

        geo_objects = []
        hazard_extraction_objects = []
        for item in response_data:
            geo_object = self._find_existing_child(
                metadata__type=PDCExtractionMetaDataType.POLYGON,
                metadata__polygon__hazard_uuid=item["uuid"],
            )
            if geo_object is None:
                geo_object = self.init_extraction(
                    metadata=PDCExtractionMetadata(
                        url=f"{etl_config.PDC_SENTRY_BASE_URL}/hp_srv/services/mags/1/json/get_mags?hazard_id={item['hazard_ID']}",
                        type=PDCExtractionMetaDataType.POLYGON,
                        is_historical=self.extraction_metadata.is_historical,
                        polygon=PdcPolygonMetadata(
                            hazard_uuid=item["uuid"], hazard_id=item["hazard_ID"], exposure_obj_id=None
                        ),
                    ),
                    parent_extraction=self.extraction_object,
                    add_to_queue=False,
                )

            exposure_extraction_obj = self._find_existing_child(
                metadata__type=PDCExtractionMetaDataType.EXPOSURE_LIST,
                metadata__exposure_list__hazard_uuid=item["uuid"],
            )
            if exposure_extraction_obj is None:
                exposure_extraction_obj = self.init_extraction(
                    metadata=PDCExtractionMetadata(
                        url=f"{etl_config.PDC_SENTRY_BASE_URL}/hp_srv/services/hazard/{item['uuid']}/exposure",
                        type=PDCExtractionMetaDataType.EXPOSURE_LIST,
                        is_historical=self.extraction_metadata.is_historical,
                        exposure_list=PDCExposurelistMetadata(
                            hazard_uuid=item["uuid"], hazard_id=item["hazard_ID"], geo_obj_id=geo_object.id
                        ),
                    ),
                    parent_extraction=self.extraction_object,
                    add_to_queue=False,
                )

            geo_metadata = PDCExtractionMetadata(**geo_object.metadata)
            geo_metadata.polygon.exposure_obj_id = exposure_extraction_obj.id  # type: ignore[union-attr]
            geo_object.metadata = geo_metadata.model_dump()
            geo_object.save()

            if geo_object.status != ExtractionData.Status.SUCCESS:
                geo_objects.append(PDCExtractionV2.task.s(geo_object.pk).set(queue=self.celery_queue))
            if exposure_extraction_obj.status != ExtractionData.Status.SUCCESS:
                hazard_extraction_objects.append(
                    PDCExtractionV2.task.si(exposure_extraction_obj.pk).set(queue=self.celery_queue)
                )

        if hazard_extraction_objects:
            chord(geo_objects)(group(hazard_extraction_objects))

    def handle_exposure_list(self, retrigger: bool, failed_int: int | None):
        # A SUCCESS row without a stored file is fetched again: there is nothing to transform
        if self.status_before_run != ExtractionData.Status.SUCCESS or not self.extraction_object.resp_data:
            try:
                self._extraction_fetch_url(
                    self.extraction_metadata.url,
                    headers=self._get_request_headers(),
                )
            except requests.HTTPError as e:
                if _is_pdc_hazard_not_found(e.response):
                    raise NoDataException from e
                raise

        if not self.extraction_object.resp_data:
            raise NoDataException

        response_data = json.loads(self.extraction_object.resp_data.read())
        if not response_data:
            raise NoDataException

        all_pks: list[int] = []
        has_pending = False
        for item in response_data:
            exposure_extraction_obj = self._find_existing_child(
                metadata__type=PDCExtractionMetaDataType.EXPOSURE_DETAIL,
                metadata__exposure_detail__exposure_id=item,
            )
            if exposure_extraction_obj is None:
                exposure_extraction_obj = self.init_extraction(
                    metadata=PDCExtractionMetadata(
                        url=f"{etl_config.PDC_SENTRY_BASE_URL}/hp_srv/services/hazard/{self.extraction_metadata.exposure_list.hazard_uuid}/exposure/{item}",  # type: ignore
                        type=PDCExtractionMetaDataType.EXPOSURE_DETAIL,
                        is_historical=self.extraction_metadata.is_historical,
                        exposure_detail=PdcExposureMetadata(
                            exposure_id=item,
                            hazard_uuid=self.extraction_metadata.exposure_list.hazard_uuid,  # type: ignore[union-attr]
                            geojson_id=self.extraction_metadata.exposure_list.geo_obj_id,  # type: ignore[union-attr]
                        ),
                    ),
                    parent_extraction=self.extraction_object,
                    add_to_queue=False,
                )
                has_pending = True
            elif exposure_extraction_obj.status != ExtractionData.Status.SUCCESS:
                has_pending = True
            all_pks.append(exposure_extraction_obj.pk)

        if not has_pending:
            return

        # A signature goes to its task's declared queue unless set, so the queues are set here: historical work
        # stays off the daily queues
        batch_tasks = [
            PDCExposureBatchTask.task.si(all_pks[i : i + PDCExposureBatchTask.BATCH_SIZE]).set(queue=self.celery_queue)
            for i in range(0, len(all_pks), PDCExposureBatchTask.BATCH_SIZE)
        ]
        # NOTE: Transform once per hazard after all the exposure details (snapshots) are extracted.
        # Event and hazard items are created once with impact items for every changed snapshot.
        transform_task = PDCTransformHandler.task.si(self.extraction_object.pk).set(
            queue=PDCTransformHandler.get_queue(self.extraction_object)
        )
        chord(batch_tasks)(transform_task.clone().on_error(transform_task))

    def handle_polygon(self):
        headers = dict(self._get_request_headers())
        for key in ("Content-Type", "Authorization"):
            headers.pop(key, None)

        self._extraction_fetch_url(self.extraction_metadata.url, headers=headers)

    def handle_exposure_detail(self):
        self._extraction_fetch_url(
            self.extraction_metadata.url,
            headers=self._get_request_headers(),
        )

    @typing.override
    def handle_extract_error(self, exc: Exception):
        try:
            return super().handle_extract_error(exc)
        except Retry:
            # Celery schedules the retry (the row is ON_RETRY)
            raise
        except Exception:
            # The polygon is optional for the transform (map asset only). Raising here breaks the
            # page's chord, so none of its exposure lists would run.
            if self.extraction_metadata.type != PDCExtractionMetaDataType.POLYGON:
                raise
            logger.exception(
                "Polygon extraction failed",
                extra=log_extra({"source": self.source_enum, "extraction": self.extraction_object.pk}),
            )
        finally:
            # A failed or empty exposure list still transforms with the hazard data only, but not while a retry is pending
            if (
                self.extraction_metadata.type == PDCExtractionMetaDataType.EXPOSURE_LIST
                and self.extraction_object.status != ExtractionData.Status.ON_RETRY
            ):
                PDCTransformHandler.task.apply_async(
                    (self.extraction_object.pk,), queue=PDCTransformHandler.get_queue(self.extraction_object)
                )

    @typing.override
    def handle_extract(self, retrigger: bool, failed_int: int | None = None):
        handler_type = self.extraction_metadata.type
        logger.info(f"Starting extraction<{self.extraction_object.pk}> with metadata: {self.extraction_metadata}")
        match handler_type:
            case PDCExtractionMetaDataType.HAZARD:
                return self.handle_type_hazard(retrigger=retrigger, failed_int=failed_int)
            case PDCExtractionMetaDataType.EXPOSURE_LIST:
                return self.handle_exposure_list(retrigger=retrigger, failed_int=failed_int)
            case PDCExtractionMetaDataType.EXPOSURE_DETAIL:
                return self.handle_exposure_detail()
            case PDCExtractionMetaDataType.POLYGON:
                return self.handle_polygon()
            case _:
                typing.assert_never(handler_type)

    @staticmethod
    def retrigger(extraction_object):
        metadata_type = extraction_object.metadata.get("type")
        if metadata_type in [PDCExtractionMetaDataType.HAZARD, PDCExtractionMetaDataType.EXPOSURE_LIST]:
            extraction_id = extraction_object.id
        elif metadata_type in [PDCExtractionMetaDataType.POLYGON, PDCExtractionMetaDataType.EXPOSURE_DETAIL]:
            extraction_id = extraction_object.parent.id
        else:
            return
        PDCExtractionV2.task.apply_async(
            args=(extraction_id,),
            kwargs={"retrigger": True, "failed_int": extraction_object.id},
            queue=PDCExtractionV2.get_queue(extraction_object),
        )

    @staticmethod
    @app.task(
        bind=True,
        base=RetryableTask,
        queue=CeleryQueue.PDC_EXTRACTION,
    )
    def task(celery_task, extraction_id, retrigger: bool = False, failed_int: int | None = None):
        PDCExtractionV2(celery_task, extraction_id).handle(retrigger=retrigger, failed_int=failed_int)


class PDCExposureBatchTask:
    """
    Processes a batch of EXPOSURE_DETAIL extractions sequentially.

    Within each batch the impact data hash (excluding the timestamp field) is compared
    between consecutive extractions.  When the hash is unchanged the extraction is marked
    NO_CHANGE and it is excluded from the Transform step.
    Batches run in parallel via Celery chord, but items within a batch are sequential so
    the comparison chain is maintained. Transform runs once on the EXPOSURE_LIST extraction
    after all the batches are completed (see PDCExtractionV2.handle_exposure_list).
    """

    BATCH_SIZE = 100
    BATCH_ITEM_MAX_RETRIES = 3

    @staticmethod
    def compute_exposure_detail_hash(resp_data: bytes) -> str:
        data = json.loads(resp_data)
        data.pop("timestamp", None)
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def __init__(self, celery_task):
        self.celery_task = celery_task

    def handle(self, extraction_pks: list[int]):
        try:
            self._process(extraction_pks)
        except SoftTimeLimitExceeded:
            # Stop before the hard limit kills the task. Mark everything unfinished as FAILED so that it can be
            # retriggered (IN_PROGRESS and PENDING rows are not).
            ExtractionData.objects.filter(
                pk__in=extraction_pks,
                status__in=[ExtractionData.Status.PENDING, ExtractionData.Status.IN_PROGRESS],
            ).update(status=ExtractionData.Status.FAILED)
            raise

    def _process(self, extraction_pks: list[int]):
        prev_hash: str | None = None
        prev_success_extraction_obj: ExtractionData | None = None
        last_extraction_obj: ExtractionData | None = None

        for pk in extraction_pks:
            extraction_obj = ExtractionData.objects.get(pk=pk)

            # Already processed on a previous run — restore its hash for comparison continuity.
            if extraction_obj.status == ExtractionData.Status.SUCCESS:
                prev_hash = extraction_obj.file_hash
                prev_success_extraction_obj = extraction_obj
                last_extraction_obj = extraction_obj
                continue

            fetcher = PDCExtractionV2(self.celery_task, pk)
            extraction_obj = fetcher.extraction_object

            if last_extraction_obj is not None:
                fetcher.extraction_metadata.exposure_detail.prev_obj_id = last_extraction_obj.id  # type: ignore[union-attr]
                fetcher.extraction_metadata.exposure_detail.prev_obj_status = str(
                    ExtractionData.Status(last_extraction_obj.status).label
                )  # type: ignore[union-attr]
                extraction_obj.metadata = fetcher.extraction_metadata.model_dump()

            extraction_obj.mark_as_started()

            for attempt in range(PDCExposureBatchTask.BATCH_ITEM_MAX_RETRIES + 1):
                try:
                    fetcher.handle_exposure_detail()
                    # Read before the row is SUCCESS, because a SUCCESS snapshot isn't fetched again. A missing or
                    # unreadable body raises, so it is retried like a failed request
                    with extraction_obj.resp_data.open("rb") as f:
                        current_hash = PDCExposureBatchTask.compute_exposure_detail_hash(f.read())
                    break
                except SoftTimeLimitExceeded:
                    # Not retried like other errors: retrying keeps the task running until the hard time limit kills
                    # it, before handle() can mark the unfinished snapshots FAILED
                    raise
                except Exception:
                    if attempt < PDCExposureBatchTask.BATCH_ITEM_MAX_RETRIES:
                        delay = RetryableTask.exponential_backoff_with_jitter(attempt)
                        logger.warning(
                            "ExposureDetail %s: attempt %d/%d failed, retrying in %.1fs",
                            pk,
                            attempt + 1,
                            PDCExposureBatchTask.BATCH_ITEM_MAX_RETRIES + 1,
                            delay,
                            extra=log_extra({"source": ExtractionData.Source.PDC}),
                        )
                        time.sleep(delay)
                    else:
                        logger.exception(
                            "ExposureDetail %s failed after %d attempts",
                            pk,
                            PDCExposureBatchTask.BATCH_ITEM_MAX_RETRIES + 1,
                            extra=log_extra({"source": ExtractionData.Source.PDC}),
                        )
                        extraction_obj.mark_as_ended(ExtractionData.Status.FAILED, update_fields=["metadata"])
            else:
                # All retries exhausted: the failed item's content is unknown, so the next item is never NO_CHANGE
                prev_hash = None
                prev_success_extraction_obj = None
                last_extraction_obj = extraction_obj
                continue

            extraction_obj.mark_as_ended(ExtractionData.Status.SUCCESS, update_fields=["metadata"])

            extraction_obj.file_hash = current_hash
            if prev_hash is not None and current_hash == prev_hash:
                extraction_obj.revision_id = prev_success_extraction_obj
                extraction_obj.source_validation_status = ExtractionData.ValidationStatus.NO_CHANGE
                extraction_obj.save(update_fields=["file_hash", "source_validation_status", "revision_id_id", "metadata"])
                logger.info("ExposureDetail %s: data unchanged, skipping transform", pk)
            else:
                extraction_obj.save(update_fields=["file_hash", "metadata"])

            prev_success_extraction_obj = extraction_obj
            prev_hash = current_hash
            last_extraction_obj = extraction_obj

    @staticmethod
    @app.task(
        bind=True,
        base=RetryableTask,
        queue=CeleryQueue.PDC_EXTRACTION,
        name="apps.etl.extraction.sources.pdc.extract.PDCExposureBatchTask.task",
    )
    def task(celery_task, extraction_pks: list[int]):
        PDCExposureBatchTask(celery_task).handle(extraction_pks)
