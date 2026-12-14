"""Cloud Tasks service for queuing notification, sign-in code and change sends."""

import datetime
import functools
import json
import logging
from typing import Any, Dict
from urllib.parse import urljoin

from google.cloud import tasks_v2
from google.protobuf import timestamp_pb2

from app.config import (
    API_KEY_HEADER_NAME,
    CLOUD_TASKS_API_KEY,
    CLOUD_TASKS_QUEUE_PATH,
    CLOUD_TASKS_SIGNIN_QUEUE_PATH,
    CLOUD_TASKS_TARGET_URL,
    ROSTER_CHANGES_QUIET_MINUTES,
    ROSTER_JOBS_API_KEY,
)

logger = logging.getLogger(__name__)


@functools.cache
def _client() -> tasks_v2.CloudTasksClient:
    """Make the Cloud Tasks client once and share it.

    Returns:
        The shared client.
    """
    return tasks_v2.CloudTasksClient()


def _enqueue(
    queue: str, url: str, body: dict, api_key: str, delay_seconds: int = 0
) -> str:
    """Queue a Cloud Task that POSTs a JSON body back to this service.

    Args:
        queue: Full resource path of the queue.
        url: Target URL the task calls.
        body: JSON body to send.
        api_key: Key sent with the task, allowed to call its route.
        delay_seconds: Delay from now before dispatching the task.

    Returns:
        Cloud Tasks task name.
    """
    client = _client()

    headers = {
        "Content-Type": "application/json",
        API_KEY_HEADER_NAME: api_key,
    }

    task: Dict[str, Any] = {
        "http_request": {
            "http_method": tasks_v2.HttpMethod.POST,
            "url": url,
            "headers": headers,
            "body": json.dumps(body).encode(),
        }
    }

    # Apply a schedule time to stagger dispatches.
    if delay_seconds > 0:
        timestamp = timestamp_pb2.Timestamp()
        timestamp.FromDatetime(
            datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=delay_seconds)
        )
        task["schedule_time"] = timestamp

    response = client.create_task(request={"parent": queue, "task": task})
    return response.name


def enqueue_send_notification(batch_id: str, delay_seconds: int) -> str:
    """Queue a Cloud Task to send a notification batch.

    Args:
        batch_id: Notification batch ID to send.
        delay_seconds: Delay from now before dispatching the task.

    Returns:
        Cloud Tasks task name.
    """
    name = _enqueue(
        CLOUD_TASKS_QUEUE_PATH,
        CLOUD_TASKS_TARGET_URL,
        {"batch_id": batch_id},
        CLOUD_TASKS_API_KEY,
        delay_seconds,
    )
    logger.info("Queued task %s for batch %s", name, batch_id)
    return name


def enqueue_signin_code(code: str, key: str) -> str:
    """Queue a Cloud Task to email a sign-in code, so the request need not wait.

    Args:
        code: The six-digit code.
        key: Hashed nonce the code is stored under, which also de-duplicates retries.

    Returns:
        Cloud Tasks task name.
    """
    # Cloud Tasks calls this same service, so its target URL gives us our own base.
    url = urljoin(CLOUD_TASKS_TARGET_URL, "/roster/tasks/send-code")
    body = {"code": code, "key": key}
    task_name = _enqueue(CLOUD_TASKS_SIGNIN_QUEUE_PATH, url, body, ROSTER_JOBS_API_KEY)
    logger.info("Queued sign-in code task %s", task_name)
    return task_name


def enqueue_roster_email(path: str, body: dict) -> str:
    """Schedule a roster email to send once things have been quiet for a while.

    Args:
        path: Which roster endpoint sends the email.
        body: What that endpoint needs.

    Returns:
        Cloud Tasks task name.
    """
    url = urljoin(CLOUD_TASKS_TARGET_URL, path)
    delay = ROSTER_CHANGES_QUIET_MINUTES * 60
    name = _enqueue(
        CLOUD_TASKS_SIGNIN_QUEUE_PATH, url, body, ROSTER_JOBS_API_KEY, delay
    )
    logger.info("Queued roster email task %s", name)
    return name
