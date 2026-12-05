import requests
import requests_mock
from django.test import SimpleTestCase, override_settings

from apps.etl.queue_stats import get_celery_queue_names, get_management_api_config, get_queue_stats, parse_queue

BROKER_SETTINGS = dict(
    CELERY_RABBITMQ_CONNECTION_STRING="amqp://monty:p%40ss@rabbitmq:5672/",
    CELERY_RABBITMQ_VHOST="celery",
    RABBITMQ_MANAGEMENT_URL=None,
)


def samples(*values, start=1_000_000, step=10_000):
    # Management API returns newest sample first
    return [{"sample": value, "timestamp": start + index * step} for index, value in enumerate(values)][::-1]


QUEUE_RESPONSE = {
    "messages_ready": 12,
    "messages_unacknowledged": 2,
    "consumers": 3,
    "messages_ready_details": {"samples": samples(20, 16, 12)},
    "messages_unacknowledged_details": {"samples": samples(2, 2, 2)},
    "message_stats": {
        "publish_details": {"rate": 0.5, "samples": samples(100, 110, 115)},
        "ack_details": {"rate": 1.0, "samples": samples(50, 70, 90)},
    },
}


@override_settings(**BROKER_SETTINGS)
class QueueStatsTest(SimpleTestCase):
    def test_management_config_is_derived_from_broker(self):
        config = get_management_api_config()
        self.assertEqual(config.base_url, "http://rabbitmq:15672")
        self.assertEqual(config.username, "monty")
        self.assertEqual(config.password, "p@ss")
        self.assertEqual(config.vhost, "celery")

    @override_settings(RABBITMQ_MANAGEMENT_URL="https://mq.example.org/")
    def test_management_url_override(self):
        self.assertEqual(get_management_api_config().base_url, "https://mq.example.org")

    def test_parse_queue(self):
        stat = parse_queue("extraction", QUEUE_RESPONSE)
        self.assertTrue(stat.exists)
        self.assertEqual((stat.messages_ready, stat.messages_unacknowledged, stat.consumers), (12, 2, 3))
        self.assertEqual((stat.publish_rate, stat.ack_rate), (0.5, 1.0))
        self.assertEqual((stat.published_in_window, stat.acked_in_window), (15, 40))

        # History is oldest first; the first sample has no previous one to compute a rate from
        self.assertEqual([sample.ready for sample in stat.history], [20, 16, 12])
        self.assertEqual([sample.publish_rate for sample in stat.history], [None, 1.0, 0.5])
        self.assertEqual([sample.ack_rate for sample in stat.history], [None, 2.0, 2.0])

    def test_parse_idle_queue_without_message_stats(self):
        stat = parse_queue("default", {"messages_ready": 0, "messages_unacknowledged": 0, "consumers": 1})
        self.assertEqual((stat.publish_rate, stat.ack_rate, stat.published_in_window), (0.0, 0.0, 0))
        self.assertEqual(stat.history, [])

    def test_get_queue_stats(self):
        names = get_celery_queue_names()
        with requests_mock.Mocker() as mocker:
            for name in names:
                mocker.get(f"http://rabbitmq:15672/api/queues/celery/{name}", json=QUEUE_RESPONSE)
            mocker.get("http://rabbitmq:15672/api/queues/celery/transform", status_code=404)

            result = get_queue_stats()

        self.assertIsNone(result.error)
        self.assertEqual([queue.name for queue in result.queues], names)
        transform = next(queue for queue in result.queues if queue.name == "transform")
        self.assertFalse(transform.exists)
        self.assertEqual(mocker.request_history[0].headers["Authorization"][:6], "Basic ")

    def test_get_queue_stats_when_broker_unreachable(self):
        with requests_mock.Mocker() as mocker:
            mocker.get(requests_mock.ANY, exc=requests.ConnectionError("refused"))
            result = get_queue_stats()

        self.assertEqual(result.queues, [])
        self.assertEqual(result.error, "Could not reach the RabbitMQ management API")
        self.assertNotIn("monty", result.error or "")

    def test_get_queue_stats_on_auth_failure(self):
        with requests_mock.Mocker() as mocker:
            mocker.get(requests_mock.ANY, status_code=401)
            result = get_queue_stats()

        self.assertEqual(result.error, "RabbitMQ management API returned HTTP 401")
