"""Entry point of the ReviewLoop worker."""

import logging
import os
import signal
import socket
import sys
from functools import partial

import github_auth
import migrate
from consumer import Consumer, Stop, connect
from handler import handle_job
import metrics
import tracing
from logs import setup_logging
from records import Recorder
from reviewer import ReviewerConfigError, make_reviewer

log = logging.getLogger("worker")


def install_signal_handlers(stop):
    """Finish the current job, then exit, on SIGTERM or SIGINT."""
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.request())


def main():
    setup_logging()
    try:
        reviewer = make_reviewer()
    except ReviewerConfigError as exc:
        # Checked first, and the message holds no key. With Compose's restart
        # policy the container is restarted, with a growing delay, and logs
        # this again: read it with "docker compose logs worker".
        log.error("the reviewer is not configured correctly, so the worker cannot start: %s",
                  exc)
        return 1
    try:
        github_auth.setup()
    except github_auth.AppConfigError as exc:
        # Never a silent fallback to GITHUB_TOKEN, and the message holds no key.
        log.error("the GitHub App is not configured correctly, so the worker cannot start: %s",
                  exc)
        return 1
    try:
        client = connect(os.environ.get("REDIS_URL", ""),
                         os.environ.get("REDIS_PASSWORD", ""))
    except ValueError:
        # The message may quote parts of the URL, so it is not logged.
        log.error("REDIS_URL is missing or invalid")
        return 1

    # Metrics never keep the worker from starting or from taking a job.
    worker_metrics = metrics.WorkerMetrics(client=client)
    metrics.install(worker_metrics)
    address = metrics.listen_address()
    metrics_server = metrics.start_server(worker_metrics, address) if address else None
    if metrics_server:
        log.info("metrics listening", extra={"port": metrics_server.server_address[1]})

    # Tracing is off unless OTEL_EXPORTER_OTLP_ENDPOINT is set, and never fails a job.
    if tracing.setup():
        log.info("tracing on")

    stop = Stop()
    install_signal_handlers(stop)
    # In the background: a database that is down never holds up a job.
    migrate.start_in_background()
    name = f"{socket.gethostname()}-{os.getpid()}"
    log.info("worker started", extra={"consumer": name})
    handler = partial(handle_job, reviewer=reviewer)
    database = migrate.settings()
    recorder = Recorder(database) if database else None
    Consumer(client, handler, name, recorder=recorder, metrics=worker_metrics).run(stop)
    if recorder:
        recorder.close()
    if metrics_server:
        metrics_server.shutdown()
    tracing.shutdown()
    client.close()
    log.info("worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
