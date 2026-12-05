"""
Queue statistics from the RabbitMQ management HTTP API.

Used by the ETL dashboard to show how much work is waiting in each Celery queue.

NOTE: With CELERY_TASK_ACKS_LATE=True and a prefetch multiplier of 1, a message stays
unacknowledged until its task finishes. So `messages_unacknowledged` is roughly
"running or reserved by a worker", and the ack rate is roughly "tasks completed per second".
"""

import datetime
import logging
import typing
from urllib.parse import quote, unquote, urlsplit

import requests
from django.conf import settings
from django.utils import timezone

from apps.etl.types import QueueHistorySample, QueueStat, QueueStats
from main.celery import CeleryQueue

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 300
SAMPLE_INCREMENT_SECONDS = 10
REQUEST_TIMEOUT_SECONDS = 5


class QueueStatsError(Exception):
    pass


class ManagementApiConfig(typing.NamedTuple):
    base_url: str
    username: str
    password: str
    vhost: str


def get_celery_queue_names() -> list[str]:
    return [value for key, value in vars(CeleryQueue).items() if key.isupper() and isinstance(value, str)]


def get_management_api_config() -> ManagementApiConfig:
    broker = urlsplit(settings.CELERY_RABBITMQ_CONNECTION_STRING)
    if not broker.hostname:
        raise QueueStatsError("Broker connection string has no host")

    base_url = settings.RABBITMQ_MANAGEMENT_URL or f"http://{broker.hostname}:15672"
    return ManagementApiConfig(
        base_url=base_url.rstrip("/"),
        username=unquote(broker.username or ""),
        password=unquote(broker.password or ""),
        vhost=settings.CELERY_RABBITMQ_VHOST,
    )


def _samples_by_timestamp(details: dict | None) -> dict[int, float]:
    if not details:
        return {}
    return {sample["timestamp"]: sample["sample"] for sample in details.get("samples", [])}


def _interval_rates(cumulative: dict[int, float]) -> dict[int, float]:
    """
    Convert cumulative counter samples into per-second rates.
    The rate at timestamp T covers the interval ending at T.
    """
    timestamps = sorted(cumulative)
    rates = {}
    for previous, current in zip(timestamps, timestamps[1:]):
        seconds = (current - previous) / 1000
        if seconds > 0:
            rates[current] = max(cumulative[current] - cumulative[previous], 0) / seconds
    return rates


def _window_total(cumulative: dict[int, float]) -> int:
    if len(cumulative) < 2:
        return 0
    return int(max(cumulative[max(cumulative)] - cumulative[min(cumulative)], 0))


def parse_queue(name: str, data: dict) -> QueueStat:
    message_stats = data.get("message_stats") or {}
    publish_cumulative = _samples_by_timestamp(message_stats.get("publish_details"))
    ack_cumulative = _samples_by_timestamp(message_stats.get("ack_details"))
    publish_rates = _interval_rates(publish_cumulative)
    ack_rates = _interval_rates(ack_cumulative)

    ready_samples = _samples_by_timestamp(data.get("messages_ready_details"))
    unacked_samples = _samples_by_timestamp(data.get("messages_unacknowledged_details"))

    history = [
        QueueHistorySample(
            timestamp=datetime.datetime.fromtimestamp(timestamp / 1000, tz=datetime.timezone.utc),
            ready=int(ready_samples[timestamp]),
            unacknowledged=int(unacked_samples.get(timestamp, 0)),
            publish_rate=publish_rates.get(timestamp),
            ack_rate=ack_rates.get(timestamp),
        )
        for timestamp in sorted(ready_samples)
    ]

    return QueueStat(
        name=name,
        exists=True,
        messages_ready=data.get("messages_ready", 0),
        messages_unacknowledged=data.get("messages_unacknowledged", 0),
        consumers=data.get("consumers", 0),
        publish_rate=(message_stats.get("publish_details") or {}).get("rate", 0.0),
        ack_rate=(message_stats.get("ack_details") or {}).get("rate", 0.0),
        published_in_window=_window_total(publish_cumulative),
        acked_in_window=_window_total(ack_cumulative),
        history=history,
    )


def missing_queue(name: str) -> QueueStat:
    return QueueStat(
        name=name,
        exists=False,
        messages_ready=0,
        messages_unacknowledged=0,
        consumers=0,
        publish_rate=0.0,
        ack_rate=0.0,
        published_in_window=0,
        acked_in_window=0,
        history=[],
    )


def fetch_queue_stats() -> list[QueueStat]:
    config = get_management_api_config()
    params = {
        "lengths_age": WINDOW_SECONDS,
        "lengths_incr": SAMPLE_INCREMENT_SECONDS,
        "msg_rates_age": WINDOW_SECONDS,
        "msg_rates_incr": SAMPLE_INCREMENT_SECONDS,
    }
    queues = []
    with requests.Session() as session:
        session.auth = (config.username, config.password)
        for name in get_celery_queue_names():
            url = f"{config.base_url}/api/queues/{quote(config.vhost, safe='')}/{quote(name, safe='')}"
            try:
                response = session.get(url, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
            except requests.RequestException as e:
                raise QueueStatsError("Could not reach the RabbitMQ management API") from e

            if response.status_code == 404:
                queues.append(missing_queue(name))
                continue
            if response.status_code != 200:
                raise QueueStatsError(f"RabbitMQ management API returned HTTP {response.status_code}")
            queues.append(parse_queue(name, response.json()))
    return queues


def get_queue_stats() -> QueueStats:
    try:
        queues = fetch_queue_stats()
        error = None
    except QueueStatsError as e:
        # NOTE: Do not include the URL in the error, it may contain credentials
        logger.warning("Failed to fetch queue stats: %s", e, exc_info=True)
        queues = []
        error = str(e)

    return QueueStats(
        fetched_at=timezone.now(),
        window_seconds=WINDOW_SECONDS,
        error=error,
        queues=queues,
    )
