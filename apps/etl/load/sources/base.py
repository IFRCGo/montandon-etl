import requests
from celery.utils.log import get_task_logger
from django.db.models import QuerySet

from apps.etl.models import PyStacLoadData
from apps.etl.transform.sources.handler import ITEM_TYPE_COLLECTION_ID_MAP
from main.configs import etl_config
from main.logging import log_extra_response
from main.managers import BulkUpdateManager

logger = get_task_logger(__name__)


HEADERS = {"Content-Type": "application/json"}


def load_collections(*, skip_collection_create: bool, timeout: int = 30) -> list[str]:
    """
    Create missing collections in eoAPI
    """
    logger.info("Sync collections")

    assert etl_config.EOAPI_STAC_API_INTERNAL is not None

    url = f"{etl_config.EOAPI_STAC_API_INTERNAL}/collections"
    # response = requests.get(f"{url}?limit={len(ITEM_TYPE_COLLECTION_ID_MAP.keys())}", headers=HEADERS)
    # NOTE : We have assigned the limit to be 50 but in actual, we need to
    # get the length from the ITEM_TYPE_COLLEcTION_ID_MAP.keys() but the issue is
    # there are more collections in the eoAPI than required which fails to get
    # the genuine collection ids using the below request.
    response = requests.get(f"{url}?limit=50", headers=HEADERS, timeout=timeout)

    if response.status_code != 200:
        logger.error(
            "Failed to load collections",
            extra=log_extra_response(response=response),
        )
        return []

    # FIXME: Make sure ITEM_TYPE_COLLECTION_ID_MAP is using ref from pystac
    existing_collections = {
        collection["id"] for collection in response.json()["collections"] if collection["id"] in ITEM_TYPE_COLLECTION_ID_MAP
    }
    collections_to_add = set(ITEM_TYPE_COLLECTION_ID_MAP.keys()).difference(existing_collections)

    remote_collections = list(existing_collections)
    if skip_collection_create:
        return remote_collections

    # Try to create missing collections (Only working in alpha eoAPI instance)
    for collection_id in collections_to_add:
        response = requests.post(
            url,
            headers=HEADERS,
            json={
                "id": collection_id,
            },
            timeout=timeout,
        )
        if response.status_code == 200:
            remote_collections.append(collection_id)
            logger.info(f"Successfully created collection id: {collection_id}")
        else:
            logger.error(
                "Failed to create collection id",
                extra=log_extra_response(
                    response=response,
                    collection_id=collection_id,
                ),
            )
    return remote_collections


def send_post_request_to_stac_api(
    *, bulk_mgr: BulkUpdateManager, py_stac_obj: PyStacLoadData, to_update: bool = False, timeout: int = 30
):
    assert etl_config.EOAPI_STAC_API_INTERNAL is not None

    url = f"{etl_config.EOAPI_STAC_API_INTERNAL}/collections/{py_stac_obj.collection_id}/items"

    if to_update:
        # Note: not to use slash(/) at the end to avoid redirection
        # due to some internal mechanism within eoapi server
        update_url = f"{url}/{py_stac_obj.item['id']}"
        response = requests.put(update_url, headers=HEADERS, json=py_stac_obj.item, timeout=timeout)
    else:
        response = requests.post(url, headers=HEADERS, json=py_stac_obj.item, timeout=timeout)

    load_status = None
    # Success (OK, Created, Accepted)
    if response.status_code in [200, 201, 202]:
        load_status = PyStacLoadData.Status.SUCCESS
        logger.info(f"Successfully loaded item {py_stac_obj.id}")
    # Client Error (400 – 499)
    else:
        if response.status_code == 409 and to_update is False:  # ConflictError
            return send_post_request_to_stac_api(
                bulk_mgr=bulk_mgr,
                py_stac_obj=py_stac_obj,
                to_update=True,
            )

        if 400 <= response.status_code <= 499:
            load_status = PyStacLoadData.Status.FAILED
        logger.error(
            "Fail to load pystac item",
            extra=log_extra_response(
                response=response,
                py_stac_obj_id=py_stac_obj.id,
            ),
        )

    if load_status is not None:
        bulk_mgr.add(
            PyStacLoadData(
                id=py_stac_obj.id,
                status=load_status,
            ),
        )


def iter_pending_py_stac(qs: QuerySet[PyStacLoadData], *, limit: int, batch_size: int = 100):
    """
    Yield up to `limit` rows (oldest first) fetching `batch_size` rows per query using keyset pagination (id < last_id).
    Keeps only one batch in memory and avoids server-side cursors (not supported with pgbouncer transaction pooling).
    """
    qs = qs.only("id", "collection_id", "item").order_by("id")
    last_id = None
    fetched = 0
    while fetched < limit:
        batch_qs = qs if last_id is None else qs.filter(id__gt=last_id)
        batch = list(batch_qs[: min(batch_size, limit - fetched)])
        if not batch:
            break
        yield from batch
        fetched += len(batch)
        last_id = batch[-1].id


def load_data(
    limit: int = etl_config.EOAPI_SYNC_LIMIT,
    skip_collection_create: bool = False,
    load_filters: dict | None = None,
):
    """Load data into STAC"""
    logger.info("Loading data start")

    if etl_config.EOAPI_STAC_API_INTERNAL is None:
        logger.warning(f"EOAPI_STAC_API_INTERNAL is not defined. {etl_config.EOAPI_STAC_API_INTERNAL}.. Skipping...")
        return

    available_collections_id = load_collections(
        skip_collection_create=skip_collection_create,
    )

    if len(available_collections_id) == 0:
        logger.warning("There is no available collections in the eoAPI.. Skipping...")
        return

    pending_py_stac_qs = PyStacLoadData.objects.filter(
        status=PyStacLoadData.Status.PENDING,
        collection_id__in=available_collections_id,
        # Held rows (historical backfills) are skipped unless asked for: load_filters={"is_historical": True}
        **{"is_historical": False, **(load_filters or {})},
    )

    bulk_mgr = BulkUpdateManager(["status"], chunk_size=500)
    for py_stac_obj in iter_pending_py_stac(pending_py_stac_qs, limit=limit):
        try:
            # TODO: Send in bulk - https://stac-utils.github.io/stac-fastapi/api/stac_fastapi/extensions/third_party/
            send_post_request_to_stac_api(
                bulk_mgr=bulk_mgr,
                py_stac_obj=py_stac_obj,
            )
        except Exception:
            logger.error("Error sending data to eoAPI", exc_info=True)
            # Something must be broken in eoAPI, let's try in another run
            break

    bulk_mgr.done()

    logger.info(f"Loading data stop: {bulk_mgr.summary()}")
