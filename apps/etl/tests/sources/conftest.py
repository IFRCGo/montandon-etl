from unittest.mock import patch
from urllib.parse import urlparse

import pytest
from celery.app.task import Task
from django.conf import settings
from django.test import override_settings
from pystac_monty.sources.common import MontyDataTransformer

from apps.etl.extraction.sources.pdc.extract import HAZARD_TYPE_MAP
from apps.etl.models import HazardType
from apps.etl.tests.common.base_settings_test import TEST_CACHES
from main.configs import etl_config


@pytest.fixture
def vcr_config(request):
    return {
        # --record-mode=once re-records against real PDC (see apps/etl/tests/cassettes/pdc/README.md)
        "record_mode": request.config.getoption("--record-mode") or "none",
        "match_on": ["method", "uri", "body"],
        "filter_headers": ["Authorization"],
        # ArcGIS login (apps.etl.utils.AccessTokenManager)
        "filter_query_parameters": ["token"],
        "filter_post_data_parameters": ["username", "password"],
        "ignore_hosts": [urlparse(etl_config.GEOCODER_URL).hostname],
    }


@pytest.fixture(scope="module")
def vcr_cassette_dir():
    return str(settings.BASE_DIR / "apps/etl/tests/cassettes/pdc")


@pytest.fixture
def sleep():
    """The historical pause and the snapshot backoff"""
    with patch("apps.etl.extraction.sources.pdc.extract.time.sleep") as sleep:
        yield sleep


@pytest.fixture
def tasks(db, vcr, sleep):
    """
    PDC end-to-end: runs the celery tasks in place (eager) and returns the ones that ran as
    (task name, args, queue, retries). Only the VOLCANO search runs, so a run makes one search per page.
    """
    ran = []
    apply = Task.apply

    def apply_on_queue(self, args=None, kwargs=None, **options):
        # A worker reads the queue from the delivery info (BaseExtractionV2.celery_queue); eager mode leaves it empty
        options["routing_key"] = options.get("routing_key") or options.get("queue")
        ran.append((self.name, tuple(args or ()), options["routing_key"], options.get("retries") or 0))
        return apply(self, args, kwargs, **options)

    with (
        override_settings(CELERY_TASK_ALWAYS_EAGER=True, CACHES=TEST_CACHES),
        patch.object(Task, "apply", apply_on_queue),
        patch.dict(HAZARD_TYPE_MAP, {"VOLCANO": HazardType.VOLCANO}, clear=True),
        patch.object(etl_config, "PDC_SENTRY_BASE_URL", "https://sentry.pdc.org"),
        patch.object(
            MontyDataTransformer,
            "base_collection_url",
            settings.BASE_DIR / "libs/pystac-monty/monty-stac-extension/examples",
        ),
    ):
        yield ran
