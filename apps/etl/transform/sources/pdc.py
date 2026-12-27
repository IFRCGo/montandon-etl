import logging
import os
from collections import defaultdict
from pathlib import Path

from django.conf import settings
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.db.models.fields.json import KT
from pystac_monty.sources.common import DataType, File, Memory
from pystac_monty.sources.pdc import PDCDataSource, PDCDataSourceType, PDCTransformer

from apps.etl.models import ExtractionData, PyStacLoadData, Transform, get_trace_id
from apps.etl.utils import write_into_temp_file
from main.celery import CeleryQueue, app
from main.configs import etl_config

from .handler import BaseTransformerHandler

logger = logging.getLogger(__name__)


class PDCTransformHandler(BaseTransformerHandler[PDCTransformer, PDCDataSource]):
    """
    Transform runs once per hazard on the EXPOSURE_LIST extraction.

    All the extracted exposure details (snapshots) with distinct changes are passed to the
    transformer at once, so the event and hazard items are created only once along with the
    impact items for each snapshot.
    """

    transformer_class = PDCTransformer
    transformer_schema = PDCDataSource
    # NOTE: Exposure list/detail may not be available; transform using hazard data only in that case
    requires_resp_data = False

    @classmethod
    def get_exposure_list_extraction(cls, extraction_obj: ExtractionData) -> ExtractionData:
        """
        Transform is done on the EXPOSURE_LIST extraction.
        NOTE: EXPOSURE_DETAIL is resolved to its parent EXPOSURE_LIST (eg: retrigger of older transforms)
        """
        from apps.etl.extraction.sources.pdc.extract import PDCExtractionMetaDataType

        if (extraction_obj.metadata or {}).get("type") == PDCExtractionMetaDataType.EXPOSURE_DETAIL:
            return extraction_obj.parent
        return extraction_obj

    @classmethod
    def get_queue(cls, extraction_obj: ExtractionData) -> str:
        """Historical backfills are transformed in their own queue so that they don't delay the daily transforms"""
        if (extraction_obj.metadata or {}).get("is_historical"):
            return CeleryQueue.PDC_HISTORICAL_TRANSFORM
        return CeleryQueue.TRANSFORM

    @classmethod
    def get_exposure_detail_extractions(cls, exposure_list_obj: ExtractionData) -> list[ExtractionData]:
        """Successful exposure details (snapshots) with distinct changes, latest snapshot first"""
        from apps.etl.extraction.sources.pdc.extract import PDCExtractionMetaDataType

        return list(
            ExtractionData.objects.filter(
                parent=exposure_list_obj,
                metadata__type=PDCExtractionMetaDataType.EXPOSURE_DETAIL,
                status=ExtractionData.Status.SUCCESS,
            )
            # Skip a snapshot only if it repeats one from the same exposure list. A match in another
            # list (eg: historical vs cron run) is still new for this one.
            .exclude(
                source_validation_status=ExtractionData.ValidationStatus.NO_CHANGE,
                revision_id__parent=exposure_list_obj,
            )
            .exclude(resp_data="")
            .exclude(resp_data__isnull=True)
            .order_by("-id")
        )

    @classmethod
    def get_same_hazard_exposure_lists(cls, exposure_list_obj: ExtractionData):
        """Exposure lists of the same hazard (eg: cron and historical fetches), including this one"""
        from apps.etl.extraction.sources.pdc.extract import PDCExtractionMetaDataType

        hazard_uuid = ((exposure_list_obj.metadata or {}).get("exposure_list") or {}).get("hazard_uuid")
        if not hazard_uuid:
            return ExtractionData.objects.none()
        # NOTE: Same expression and condition as the etl_pdc_list_hazard_uuid_idx index
        return ExtractionData.objects.alias(list_hazard_uuid=KT("metadata__exposure_list__hazard_uuid")).filter(
            source=ExtractionData.Source.PDC,
            list_hazard_uuid=hazard_uuid,
            metadata__type=PDCExtractionMetaDataType.EXPOSURE_LIST,
        )

    @classmethod
    def get_winning_exposure_list_id(cls, exposure_list_obj: ExtractionData) -> int | None:
        """
        The list to transform instead of this one, None if this one wins. The newest list with a stored snapshot wins:
        without snapshots there are no impact items, and the event item gets fewer countries. If no list has a
        snapshot, the newest successful list wins.
        """
        snapshots = ExtractionData.objects.filter(
            parent=OuterRef("pk"), status=ExtractionData.Status.SUCCESS, resp_data__gt=""
        )
        lists = cls.get_same_hazard_exposure_lists(exposure_list_obj).annotate(has_snapshot=Exists(snapshots))
        newer = Q(pk__gt=exposure_list_obj.pk)
        if lists.filter(pk=exposure_list_obj.pk, has_snapshot=True).exists():
            better = Q(has_snapshot=True) & newer
        else:
            better = Q(has_snapshot=True) | (Q(status=ExtractionData.Status.SUCCESS) & newer)
        return lists.filter(better).order_by("-has_snapshot", "-pk").values_list("pk", flat=True).first()

    @classmethod
    def delete_replaced_pending_rows(cls, new_rows: QuerySet[PyStacLoadData]):
        """
        Delete the older pending rows of the items in new_rows (from other fetches of the hazard). A row that is
        pushed late (held, or retried after an eoAPI error) would overwrite the newer item.
        """
        rows = list(new_rows.order_by("id").only("id", "collection_id", "item_id", "is_historical"))
        if not rows:
            return
        item_ids: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            item_ids[row.collection_id].append(row.item_id)

        for collection_id, collection_item_ids in item_ids.items():
            older_rows = PyStacLoadData.objects.filter(
                status=PyStacLoadData.Status.PENDING,
                collection_id=collection_id,
                item_id__in=collection_item_ids,
                id__lt=rows[0].pk,
            )
            if rows[0].is_historical:
                # Live rows load within minutes. Without them the items are missing in STAC until the bulk push
                older_rows = older_rows.filter(is_historical=True)
            older_rows.delete()

    @classmethod
    def handle_transformation(cls, extraction_id: int, version: str):
        extraction_obj = cls.get_exposure_list_extraction(ExtractionData.objects.get(id=extraction_id))
        trace_id = get_trace_id(extraction_obj)
        own_pending_rows = PyStacLoadData.objects.filter(
            transform_id__in=Transform.objects.filter(extraction=extraction_obj, trace_id=trace_id),
            status=PyStacLoadData.Status.PENDING,
        )

        # One fetch wins: the STAC item ids are the same for every fetch of a hazard, and the last load wins.
        # The row id orders the fetches; it doesn't change when a row is retried (started_at/ended_at do).
        winning_list_id = cls.get_winning_exposure_list_id(extraction_obj)
        if winning_list_id is not None:
            own_pending_rows.delete()
            logger.info(
                "Skipping transform: another fetch of the same hazard wins",
                extra={"extraction_id": extraction_obj.pk, "winning_extraction_id": winning_list_id},
            )
            transform_obj = Transform.objects.filter(extraction=extraction_obj, trace_id=trace_id).first()
            if not transform_obj:
                transform_obj = Transform.objects.create(extraction=extraction_obj, trace_id=trace_id, version=version)
            # A SUCCESS Transform row marks the list as handled: the sweeper doesn't transform it again, and the
            # dashboard doesn't show it as waiting
            transform_obj.mark_as_started()
            transform_obj.metadata["skipped"] = {"reason": "other_exposure_list", "exposure_list_id": winning_list_id}
            transform_obj.mark_as_ended(Transform.Status.SUCCESS, update_fields=["metadata"])
            return

        # The pending items of a previous transform (eg: retrigger) are replaced only after this one succeeds, so a
        # failed re-transform keeps them and the event and hazard items aren't duplicated in the load table.
        previous_max_id = own_pending_rows.order_by("-id").values_list("id", flat=True).first()
        super().handle_transformation(extraction_obj.pk, version)
        # A fetch that won during this transform may already have its rows in the load table with lower ids, so the
        # rows written here would load last: drop them.
        if cls.get_winning_exposure_list_id(extraction_obj) is not None:
            logger.info(
                "Dropping transformed items: another fetch of the same hazard won during the transform",
                extra={"extraction_id": extraction_obj.pk},
            )
            own_pending_rows.delete()
        elif (
            # The same Transform row as the base handler's
            (transform_obj := Transform.objects.filter(extraction=extraction_obj, trace_id=trace_id).first())
            and transform_obj.status == Transform.Status.SUCCESS
        ):
            if previous_max_id is not None:
                own_pending_rows.filter(id__lte=previous_max_id).delete()
            cls.delete_replaced_pending_rows(own_pending_rows)

    @classmethod
    def get_schema_data(cls, extraction_obj: ExtractionData, dir_uuid: str):
        tmp_dir_path = Path("/tmp") / extraction_obj.get_source_display() / dir_uuid
        if not os.path.isdir(tmp_dir_path):
            os.makedirs(tmp_dir_path, exist_ok=True)

        metadata: dict | None = extraction_obj.metadata
        if not metadata:
            raise Exception("Metadata is not defined")
        from apps.etl.extraction.sources.pdc.extract import (
            PDCExtractionMetadata,
            PDCExtractionMetaDataType,
        )

        input_metadata = PDCExtractionMetadata(**metadata)

        if input_metadata.type != PDCExtractionMetaDataType.EXPOSURE_LIST:
            raise Exception(f"PDC transform is only supported for EXPOSURE_LIST, got {input_metadata.type}")

        hazard_obj = extraction_obj.parent
        source_url = extraction_obj.url
        hazard_uuid = input_metadata.exposure_list.hazard_uuid  # type: ignore[union-attr]
        geojson_id = input_metadata.exposure_list.geo_obj_id  # type: ignore[union-attr]

        geo_json_obj = ExtractionData.objects.filter(id=geojson_id, status=ExtractionData.Status.SUCCESS).first()

        # NOTE: The polygon is only used for the map asset, which is skipped when the path is empty
        geojson_path = ""
        if geo_json_obj and geo_json_obj.resp_data:
            geojson_path = geo_json_obj.resp_data.url
        else:
            logger.warning(
                "Polygon data not available, transforming without the map asset",
                extra={"extraction_id": extraction_obj.id},
            )

        with hazard_obj.resp_data.open("rb") as f:
            file_content = f.read()
        # FIXME: Why do we have delete=False? We need to delete this in post action
        tmp_hazard_file = write_into_temp_file(file_content, tmp_dir_path)

        exposure_detail_data: list[File | Memory] = []
        for exposure_detail_obj in cls.get_exposure_detail_extractions(extraction_obj):
            with exposure_detail_obj.resp_data.open("rb") as f:
                file_content = f.read()
            # FIXME: Why do we have delete=False? We need to delete this in post action
            tmp_exposure_detail_file = write_into_temp_file(file_content, tmp_dir_path)
            exposure_detail_data.append(File(path=tmp_exposure_detail_file.name, data_type=DataType.FILE))

        if not exposure_detail_data:
            logger.warning(
                "Exposure detail data not available, transforming without exposure detail",
                extra={"extraction_id": extraction_obj.id},
            )

        result = cls.transformer_schema(
            data=PDCDataSourceType(
                source_url=source_url,
                uuid=hazard_uuid,
                hazard_data=File(path=tmp_hazard_file.name, data_type=DataType.FILE),
                exposure_detail_data=exposure_detail_data,
                geojson_path=geojson_path,
            ),
            eoapi_url=etl_config.EOAPI_STAC_API_PUBLIC,
        )

        return result

    @staticmethod
    @app.task(queue=CeleryQueue.TRANSFORM)
    def task(extraction_id):
        return PDCTransformHandler().handle_transformation(extraction_id, settings.PDC_TRANSFORMER_VERSION)
