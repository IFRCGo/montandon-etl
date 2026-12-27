"""
Builds the hand-made cassettes in apps/etl/tests/cassettes/pdc from apps/etl/tests/dataset/pdc. The failure cases
(429, 5xx) can't be recorded from PDC. See apps/etl/tests/cassettes/pdc/README.md.

    PYTHONPATH=. python scripts/build_pdc_cassettes.py
"""

import copy
import json
import os
from datetime import date, datetime
from pathlib import Path

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "main.settings")
django.setup()

from vcr.request import Request  # noqa: E402
from vcr.serialize import serialize  # noqa: E402
from vcr.serializers import yamlserializer  # noqa: E402

from apps.etl.extraction.sources.pdc.extract import (  # noqa: E402
    PDC_HAZARD_ORDER,
    Pagination,
    PdcHazardInputMetadata,
    Restriction,
)

BASE_URL = "https://sentry.pdc.org/hp_srv/services"
ROOT = Path(__file__).parents[1]
DATASET = ROOT / "apps/etl/tests/dataset/pdc"
CASSETTE_DIR = ROOT / "apps/etl/tests/cassettes/pdc"

HAZARDS = json.loads((DATASET / "hazard_data.json").read_text())
H1, H2 = HAZARDS
SNAPSHOT_A = json.loads((DATASET / "exposure_detail.json").read_text())["1751032040.9863468"]
E1, E2, E3 = "1751032040.9863468", "1751035640.0", "1751039240.0"
POLYGON = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [[[-98.7, 19.0], [-98.6, 19.0], [-98.6, 19.1], [-98.7, 19.0]]]},
            "properties": {},
        }
    ],
}
EMPTY_POLYGON = {"type": "FeatureCollection", "features": []}

FIX_WINDOW = (date(2025, 6, 1), date(2025, 8, 1))
CRON_START = date(2025, 6, 1)


def ms(value: date | datetime) -> str:
    # Same as apps/etl/etl_tasks/pdc.py (naive datetime in the Django time zone)
    if not isinstance(value, datetime):
        value = datetime.strptime(str(value), "%Y-%m-%d")
    return str(int(value.timestamp() * 1000))


def synthetic_hazard(i: int) -> dict:
    return {
        "category_ID": "EVENT",
        "create_Date": "1751031662250",
        "end_Date": "1752842455468",
        "hazard_ID": 900000 + i,
        "hazard_Name": f"Volcano {i}",
        "latitude": 19.023,
        "longitude": -98.622,
        "severity_ID": "WARNING",
        "snc_url": None,
        "start_Date": "1751031120000",
        "status": "A",
        "type_ID": "VOLCANO",
        "uuid": f"00000000-0000-4000-8000-{i:012d}",
        # A warning: the transform makes no items, which keeps the paging tests fast
        "description": "A Volcanic Ash Advisory was issued.",
    }


def response(body, status: int = 200, headers: dict | None = None) -> dict:
    messages = {200: "OK", 404: "Not Found", 429: "Too Many Requests", 500: "Internal Server Error"}
    return {
        "status": {"code": status, "message": messages[status]},
        "headers": {k: [v] for k, v in (headers or {}).items()},
        "body": {"string": json.dumps(body)},
    }


def search(start, end, page: int, hazards: list, status: int = 200, headers: dict | None = None):
    body = PdcHazardInputMetadata(
        pagination=Pagination(page=page, pagesize=100),
        restrictions=[
            [
                # Same as the tasks: start - 1, as PDC's GREATER_THAN is strict
                Restriction(searchType="GREATER_THAN", createDate=str(int(ms(start)) - 1)),
                Restriction(searchType="EQUALS", typeId="VOLCANO"),
                Restriction(searchType="LESS_THAN", createDate=ms(end)),
                Restriction(searchType="EQUALS", categoryId="EVENT"),
            ]
        ],
    ).model_dump(exclude={"prev_hazard_page_obj_id"})
    request = Request(
        "POST",
        f"{BASE_URL}/hazards/t/json/search_hazard",
        json.dumps({**body, "order": PDC_HAZARD_ORDER}),
        {"Content-Type": "application/json"},
    )
    return request, response(hazards if status == 200 else {"error": "x"}, status, headers)


def get(path: str, body, status: int = 200, error_body=None):
    return Request("GET", f"{BASE_URL}/{path}", None, {}), response(
        body if status == 200 else error_body or {"error": "x"}, status
    )


def polygon(hazard: dict, body=POLYGON, status: int = 200):
    return get(f"mags/1/json/get_mags?hazard_id={hazard['hazard_ID']}", body, status)


def exposure_list(hazard: dict, body: list, status: int = 200):
    # PDC's own 404 body for a hazard without exposure data
    not_found = {"status": "NOT_FOUND", "message": f"Hazard uuid {{{hazard['uuid']}}} not found."}
    return get(f"hazard/{hazard['uuid']}/exposure", body, status, error_body=not_found if status == 404 else None)


def snapshot(hazard: dict, exposure_id: str, body: dict | None = None, status: int = 200):
    return get(f"hazard/{hazard['uuid']}/exposure/{exposure_id}", body or SNAPSHOT_A, status)


def snapshot_at(timestamp: str) -> dict:
    data = copy.deepcopy(SNAPSHOT_A)
    data["timestamp"] = float(timestamp)
    return data


def failing(interaction_fn, *args, times: int = 4, status: int = 500):
    """1 try + 3 retries (BaseExtractionV2.MAX_RETRY_LIMIT, PDCExposureBatchTask.BATCH_ITEM_MAX_RETRIES)"""
    return [interaction_fn(*args, status=status) for _ in range(times)]


def fixture_run(window=FIX_WINDOW, page=None, poly_h1=None, list_h1=None, snapshots=None):
    """
    A run over the fixture hazards: H1 (one snapshot) and H2 (no snapshots). Each argument replaces the
    interactions of that part.
    """
    return [
        *(page or [search(*window, 1, HAZARDS)]),
        *(poly_h1 if poly_h1 is not None else [polygon(H1)]),
        polygon(H2),
        *(list_h1 if list_h1 is not None else [exposure_list(H1, [E1])]),
        *(snapshots if snapshots is not None else [snapshot(H1, E1)]),
        exposure_list(H2, []),
    ]


def synthetic_page(window, page: int, ids: range):
    hazards = [synthetic_hazard(i) for i in ids]
    return [
        search(*window, page, hazards),
        *[polygon(hazard, EMPTY_POLYGON) for hazard in hazards],
        *[exposure_list(hazard, []) for hazard in hazards],
    ]


PAGING_WINDOW = (date(2024, 1, 1), date(2024, 2, 1))
FULL_PAGE_WINDOW = (date(2024, 3, 1), date(2024, 4, 1))
CRON_NOW = datetime(2025, 7, 1)

CASSETTES = {
    # One file per page: pre-commit allows files up to 100 KB
    "test_historical_chunk_over_three_pages": synthetic_page(PAGING_WINDOW, 1, range(0, 100)),
    "test_historical_chunk_over_three_pages.page-2": synthetic_page(PAGING_WINDOW, 2, range(100, 200)),
    "test_historical_chunk_over_three_pages.page-3": synthetic_page(PAGING_WINDOW, 3, range(200, 237)),
    "test_exactly_100_results_then_an_empty_page_and_a_rerun": [
        *synthetic_page(FULL_PAGE_WINDOW, 1, range(0, 100)),
        search(*FULL_PAGE_WINDOW, 2, []),
    ],
    "test_exactly_100_results_then_an_empty_page_and_a_rerun.rerun": [
        search(*FULL_PAGE_WINDOW, 1, [synthetic_hazard(i) for i in range(100)]),
    ],
    "test_rate_limit_storm_then_recovery": fixture_run(
        page=[
            *[search(*FIX_WINDOW, 1, [], status=429, headers={"Retry-After": "30"}) for _ in range(3)],
            search(*FIX_WINDOW, 1, HAZARDS),
        ]
    ),
    "test_rate_limited_on_every_attempt_ends_failed": [
        search(*FIX_WINDOW, 1, [], status=429, headers={"Retry-After": "30"}) for _ in range(11)
    ],
    "test_retry_after_that_is_not_whole_seconds[http-date]": fixture_run(
        page=[
            search(*FIX_WINDOW, 1, [], status=429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}),
            search(*FIX_WINDOW, 1, HAZARDS),
        ]
    ),
    "test_retry_after_that_is_not_whole_seconds[decimal]": fixture_run(
        page=[
            search(*FIX_WINDOW, 1, [], status=429, headers={"Retry-After": "1.5"}),
            search(*FIX_WINDOW, 1, HAZARDS),
        ]
    ),
    "test_failed_exposure_list_still_transforms_the_hazard[5xx]": fixture_run(
        list_h1=failing(exposure_list, H1, [E1]), snapshots=[]
    ),
    "test_failed_exposure_list_still_transforms_the_hazard[timeout]": fixture_run(list_h1=[], snapshots=[]),
    "test_exposure_list_404_is_no_data": fixture_run(list_h1=[exposure_list(H1, [], status=404)], snapshots=[]),
    "test_failed_polygon_does_not_block_exposure_lists": fixture_run(poly_h1=failing(polygon, H1)),
    "test_snapshot_after_a_failed_snapshot_is_compared_again": fixture_run(
        list_h1=[exposure_list(H1, [E1, E2, E3])],
        snapshots=[snapshot(H1, E1), *failing(snapshot, H1, E2), snapshot(H1, E3, snapshot_at(E3))],
    ),
    "test_soft_time_limit_in_batch_marks_unfinished_snapshots_failed": fixture_run(
        list_h1=[exposure_list(H1, [E1, E2, E3])],
        snapshots=[snapshot(H1, E1), snapshot(H1, E2, status=500)],
    ),
    "cron_then_historical": [
        *fixture_run(window=(CRON_START, CRON_NOW)),
        *fixture_run(),
    ],
    "test_historical_rows_do_not_move_the_cron_start_date": [
        search(CRON_START, CRON_NOW, 1, []),
        search(date(2025, 1, 1), date(2030, 1, 1), 1, []),
        search(CRON_NOW, datetime(2025, 7, 2), 1, []),
    ],
    "test_retrigger_fetches_only_the_failed_row[page]": [
        *failing(search, *FIX_WINDOW, 1, []),
        *fixture_run(),
        search(*FIX_WINDOW, 1, HAZARDS),
    ],
    "test_retrigger_fetches_only_the_failed_row[polygon]": [
        *fixture_run(poly_h1=failing(polygon, H1)),
        polygon(H1),
        polygon(H1),
    ],
    "test_retrigger_fetches_only_the_failed_row[exposure_list]": [
        *fixture_run(list_h1=failing(exposure_list, H1, [E1]), snapshots=[]),
        exposure_list(H1, [E1]),
        snapshot(H1, E1),
    ],
    "test_retrigger_does_not_fetch_a_finished_exposure_list": [
        *fixture_run(snapshots=failing(snapshot, H1, E1)),
        snapshot(H1, E1),
    ],
    "test_retrigger_fetches_only_the_failed_row[snapshot]": [
        *fixture_run(snapshots=failing(snapshot, H1, E1)),
        snapshot(H1, E1),
        snapshot(H1, E1),
    ],
    "test_sweeper_retries_failed_rows_three_times_and_retransforms_stale_lists": fixture_run(
        list_h1=failing(exposure_list, H1, [E1], times=4 * 4), snapshots=[]
    ),
}


if __name__ == "__main__":
    for name, interactions in CASSETTES.items():
        requests, responses = zip(*interactions)
        cassette = serialize({"requests": requests, "responses": responses}, yamlserializer)
        (CASSETTE_DIR / f"{name}.yaml").write_text(cassette)
        print(f"{name}.yaml: {len(interactions)} interactions")
