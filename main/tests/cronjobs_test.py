from main.celery import CeleryQueue
from main.cronjobs import SCHEDULES

UPTIME_CHECKS = {name: job for name, job in SCHEDULES.items() if name.startswith("celery_queue_uptime_")}


def test_uptime_checks_run_on_the_queue_they_check():
    assert {name: job.options.get("queue") for name, job in UPTIME_CHECKS.items()} == {
        name: job.args[0] for name, job in UPTIME_CHECKS.items()
    }


def test_uptime_checks_cover_every_celery_queue():
    queues = {value for name, value in vars(CeleryQueue).items() if not name.startswith("_")}
    assert {job.args[0] for job in UPTIME_CHECKS.values()} == queues
