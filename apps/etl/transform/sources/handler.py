import abc
import logging
import typing
import uuid

from django.conf import settings
from pystac_monty.geocoding import TheirGeocoder
from pystac_monty.sources.common import MontyDataTransformer

from apps.etl.models import ExtractionData, PyStacLoadData, Transform, get_trace_id
from apps.etl.utils import generate_item_index_fields_values, remove_tmp_directory
from main.celery import app
from main.configs import etl_config
from main.logging import log_extra
from main.managers import BulkCreateManager
from main.sentry import SentryTag

logger = logging.getLogger(__name__)

# FIXME: Instead of literal use enum from pystac
ITEM_TYPE_COLLECTION_ID_MAP = {
    "idmc-idu-events": PyStacLoadData.ItemType.EVENT,
    "idmc-idu-impacts": PyStacLoadData.ItemType.IMPACT,
    "idmc-gidd-events": PyStacLoadData.ItemType.EVENT,
    "idmc-gidd-impacts": PyStacLoadData.ItemType.IMPACT,
    "gfd-events": PyStacLoadData.ItemType.EVENT,
    "gfd-impacts": PyStacLoadData.ItemType.IMPACT,
    "gfd-hazards": PyStacLoadData.ItemType.HAZARD,
    "ifrcevent-events": PyStacLoadData.ItemType.EVENT,
    "ifrcevent-impacts": PyStacLoadData.ItemType.IMPACT,
    "desinventar-events": PyStacLoadData.ItemType.EVENT,
    "desinventar-impacts": PyStacLoadData.ItemType.IMPACT,
    # "desinventar-hazards": PyStacLoadData.ItemType.HAZARD, # NOTE : There are no hazard item
    "pdc-events": PyStacLoadData.ItemType.EVENT,
    "pdc-hazards": PyStacLoadData.ItemType.HAZARD,
    "pdc-impacts": PyStacLoadData.ItemType.IMPACT,
    "glide-events": PyStacLoadData.ItemType.EVENT,
    "glide-hazards": PyStacLoadData.ItemType.HAZARD,
    "emdat-events": PyStacLoadData.ItemType.EVENT,
    "emdat-hazards": PyStacLoadData.ItemType.HAZARD,
    "emdat-impacts": PyStacLoadData.ItemType.IMPACT,
    "ibtracs-events": PyStacLoadData.ItemType.EVENT,
    "ibtracs-hazards": PyStacLoadData.ItemType.HAZARD,
    "usgs-events": PyStacLoadData.ItemType.EVENT,
    "usgs-hazards": PyStacLoadData.ItemType.HAZARD,
    "usgs-impacts": PyStacLoadData.ItemType.IMPACT,
    "gdacs-events": PyStacLoadData.ItemType.EVENT,
    "gdacs-impacts": PyStacLoadData.ItemType.IMPACT,
    "gdacs-hazards": PyStacLoadData.ItemType.HAZARD,
    "cems-events": PyStacLoadData.ItemType.EVENT,
    "cems-impacts": PyStacLoadData.ItemType.IMPACT,
    "cems-hazards": PyStacLoadData.ItemType.HAZARD,
    "cems-response": PyStacLoadData.ItemType.RESPONSE,
    "charter-events": PyStacLoadData.ItemType.EVENT,
    "charter-hazards": PyStacLoadData.ItemType.HAZARD,
    "charter-response": PyStacLoadData.ItemType.RESPONSE,
}


Transformer = typing.TypeVar("Transformer", bound=MontyDataTransformer)
TransformerSchema = typing.TypeVar("TransformerSchema")


class BaseTransformerHandler(abc.ABC, typing.Generic[Transformer, TransformerSchema]):
    transformer_class: typing.Type[Transformer]
    transformer_schema: typing.Type[TransformerSchema]
    # NOTE: Set to False for sources which can be transformed without extraction response data
    requires_resp_data: bool = True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if getattr(cls, "transformer_class", None) is None:
            raise NotImplementedError(f"Please define transformer_class for {cls}")
        if getattr(cls, "get_schema_data", None) is None:
            raise NotImplementedError(f"Please define get_schema_data method for {cls}")

    @classmethod
    @abc.abstractmethod
    def get_schema_data(cls, extraction_obj: ExtractionData) -> TransformerSchema:
        raise NotImplementedError()

    @classmethod
    def get_success_percentage(cls, failed_rows: int, skipped_rows: int, total_rows: int) -> float:
        if not total_rows:
            return 0
        processed_rows = total_rows - skipped_rows
        if processed_rows <= 0:
            # Every row was skipped by a rule and none failed
            return 100
        return 100 * (1 - (failed_rows / processed_rows))

    @classmethod
    def handle_transformation(cls, extraction_id: int, version: str):
        logger.info("Transformation started")
        extraction_obj = ExtractionData.objects.get(id=extraction_id)

        if cls.requires_resp_data and not extraction_obj.resp_data:
            logger.info("Transformation ended because there is no data")
            return
        trace_id = get_trace_id(extraction_obj)
        transform_obj = Transform.objects.filter(
            extraction=extraction_obj,
            trace_id=trace_id,
        ).first()
        if not transform_obj:
            transform_obj = Transform.objects.create(
                extraction=extraction_obj,
                trace_id=trace_id,
                version=version,
            )

        SentryTag.set_tags(
            {
                SentryTag.Tag.SOURCE: ExtractionData.Source(extraction_obj.source).label,
                SentryTag.Tag.TRACE_ID: extraction_obj.trace_id,
            }
        )

        transform_obj.mark_as_started()
        dir_uuid = str(uuid.uuid4())

        try:
            geocoder = TheirGeocoder(etl_config.GEOCODER_URL)

            schema = cls.get_schema_data(extraction_obj, dir_uuid)
            transformer = cls.transformer_class(schema, geocoder)

            transformed_items = transformer.get_stac_items()

            cls.load_stac_item_to_queue(transform_obj, transformed_items)
            summary = transformer.transform_summary
            # The Transform row is reused, so the metadata of a previous run is replaced
            transform_obj.metadata = {
                "summary": {
                    "failed_rows": summary.failed_rows,
                    "total_rows": summary.total_rows,
                    "skipped_rows": summary.skipped_rows,
                }
            }

            success_percentage = cls.get_success_percentage(summary.failed_rows, summary.skipped_rows, summary.total_rows)

            if success_percentage >= settings.TRANSFORM_SUCCESS_RATE:
                transform_obj.mark_as_ended(Transform.Status.SUCCESS, update_fields=["metadata"])
            else:
                transform_obj.mark_as_ended(Transform.Status.FAILED, update_fields=["metadata"])
                # Only this attempt's rows: the Transform row is reused, so earlier rows come from a previous run
                PyStacLoadData.objects.filter(transform_id=transform_obj, created_at__gte=transform_obj.started_at).delete()
            logger.info("Transformation ended")

            # Clean up tmp files
            remove_tmp_directory(extraction_obj, dir_uuid)

        except Exception as e:
            logger.error(
                "Transformation failed",
                exc_info=True,
                extra=log_extra({"extraction_id": extraction_obj.id}),
            )
            # Delete the directory incase of failures
            remove_tmp_directory(extraction_obj, dir_uuid)

            transform_obj.mark_as_ended(Transform.Status.FAILED)
            raise e

    @classmethod
    def load_stac_item_to_queue(cls, transform_obj: Transform, transform_items):
        logger.info("Loading data into queue")
        # Copied onto each load row, so the loader skips held rows with an index instead of joining the extraction
        is_historical = bool((transform_obj.extraction.metadata or {}).get("is_historical"))
        bulk_mgr = BulkCreateManager(chunk_size=50)
        for item in transform_items:
            # FIXME: We need to check if we have collection_id
            item_type = ITEM_TYPE_COLLECTION_ID_MAP[item.collection_id]
            transformed_item_dict = item.to_dict()
            transformed_item_dict["properties"]["monty:etl_id"] = str(uuid.uuid4())
            try:
                item_id, item_datetime, item_primary_country = generate_item_index_fields_values(transformed_item_dict)
            except KeyError:
                logging.error("Missing key information", exc_info=True)
                continue
            bulk_mgr.add(
                PyStacLoadData(
                    transform_id=transform_obj,
                    is_historical=is_historical,
                    collection_id=item.collection_id,
                    trace_id=get_trace_id(transform_obj),
                    item=transformed_item_dict,
                    item_type=item_type,
                    item_id=item_id,
                    item_datetime=item_datetime,
                    item_primary_country=item_primary_country,
                )
            )

        bulk_mgr.done()

        logger.info("Loading data into queue successfully.")

    @staticmethod
    @app.task
    def task(extraction_id: int) -> None:
        """
        Not NotImplemented due to celery limitation with classmethod
        Eg: return XYZTransformHandler.handle_transformation(extraction_id)
        """
        raise NotImplementedError()
