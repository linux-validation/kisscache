# -*- coding: utf-8 -*-
# vim: set ts=4
#
# Copyright 2019 Linaro Limited
#
# Author: Rémi Duraffort <remi.duraffort@linaro.org>
#
# SPDX-License-Identifier: MIT

import contextlib
from datetime import timedelta
import logging
import math
import pathlib
import requests
import time

from celery import shared_task
from celery.utils.log import get_task_logger

from django.conf import settings
from django.db import DatabaseError, OperationalError
from django.template.defaultfilters import filesizeformat
from django.utils import timezone

from kiss_cache.__about__ import __version__
from kiss_cache.models import FetchLog, Resource, Statistic
from kiss_cache.utils import requests_retry

# Setup the loggers
logging.getLogger("requests").setLevel(logging.WARNING)
LOG = get_task_logger(__name__)


@shared_task(bind=True, ignore_result=True)
def fetch(self, url, extra_headers=None):
    # TODO: should the resource be removed from the db if an exception is
    # raised (instead of setting a 50x status_code?)
    if extra_headers is None:
        extra_headers = {}
    LOG.info("Fetching '%s'", url)
    # Grab the object from the database. A url is unique by its headers, so the
    # same headers used by the caller identify the resource to download.
    try:
        res = Resource.objects.get(
            url=url, headers_hash=Resource.hash_headers(extra_headers)
        )
    except Resource.DoesNotExist:
        LOG.error("Resource db object does not exist for '%s'", url)
        return
    except OperationalError as exc:
        # The database is unreachable or out of connections: retry later
        # rather than leaving the resource scheduled forever.
        LOG.error("Unable to reach the database for '%s'", url)
        raise self.retry(exc=exc, countdown=5, max_retries=12)

    stats = {"attempts": 0, "first_byte": None}
    started_at = timezone.now()
    start = time.time()
    try:
        download(res, url, extra_headers, stats)
    finally:
        log_fetch(res, started_at, time.time() - start, stats)


def log_fetch(res, started_at, duration, stats):
    """Log and store the outcome of one download from the origin"""
    with contextlib.suppress(Resource.DoesNotExist):
        res.refresh_from_db()
    try:
        size = pathlib.Path(res.fullpath).stat().st_size
    except OSError:
        size = 0
    entry = FetchLog(
        started_at=started_at,
        origin=FetchLog.origin_of(res.url),
        size=size,
        duration=round(duration, 2),
        first_byte=stats["first_byte"],
        attempts=stats["attempts"],
        status_code=res.status_code,
    )
    LOG.info(
        "fetch origin=%s status=%d size=%d duration=%.2f first_byte=%s attempts=%d speed=%.2f",
        entry.origin,
        entry.status_code,
        entry.size,
        entry.duration,
        "-" if entry.first_byte is None else f"{entry.first_byte:.2f}",
        entry.attempts,
        entry.speed,
    )
    try:
        entry.save()
    except DatabaseError as exc:
        LOG.warning("Unable to save the fetch log: %s", exc)


def download(res, url, extra_headers, stats):
    """Download res from the origin, updating stats (attempts, first_byte)"""
    # Create the directory
    try:
        base = pathlib.Path(settings.DOWNLOAD_PATH)
        (base / res.path).parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    except OSError as exc:
        LOG.error("Unable to create the directory '%s'", str((base / res.path)))
        LOG.exception(exc)
        Resource.objects.filter(pk=res.pk).update(
            state=Resource.STATE_FINISHED, status_code=500
        )
        Statistic.failures(1)
        return

    # Keep track of the total amount of data
    size = 0
    retries = 0
    max_retries = settings.RESOURCE_PARTIAL_DOWLOAD_RETRIES
    # TODO: make this idempotent to allow for task restart
    try:
        while retries < max_retries:
            # Download the resource
            # * stream back the result
            # * only accept plain content (not gzipped) so Content-Length is known
            # * with a timeout
            try:
                # Use a range header if this is a retry
                headers = {
                    "Accept-Encoding": "",
                    "User-Agent": f"KissCache/{__version__}",
                }
                if size:
                    headers["Range"] = f"bytes={size}-"

                headers = {**headers, **extra_headers}
                stats["attempts"] += 1
                sent = time.time()
                req = requests_retry().get(
                    res.url,
                    stream=True,
                    headers=headers,
                    timeout=settings.DOWNLOAD_TIMEOUT,
                )
                if stats["first_byte"] is None:
                    stats["first_byte"] = round(time.time() - sent, 2)
            except requests.RequestException as exc:
                LOG.error("Unable to connect to '%s'", url)
                LOG.exception(exc)
                Resource.objects.filter(pk=res.pk).update(
                    state=Resource.STATE_FINISHED, status_code=502
                )
                Statistic.failures(1)
                return

            # When retrying range requests should work, hence status_code is 206
            if retries > 0 and size:
                if req.status_code != 206:
                    LOG.error("Unable to issue range requests when retrying")
                    req.status_code = 502
                else:
                    req.status_code = 200

            # Update the status code
            if req.status_code != 200:
                Resource.objects.filter(pk=res.pk).update(
                    status_code=req.status_code, state=Resource.STATE_FINISHED
                )
                Statistic.failures(1)
                LOG.error("'%s' returned %d", url, req.status_code)
                req.close()
                return
            Resource.objects.filter(pk=res.pk).update(status_code=200)
            res.refresh_from_db()

            if retries == 0:
                # Store Content-Length and Content-Type
                Resource.objects.filter(pk=res.pk).update(
                    content_length=req.headers.get("Content-Length"),
                    content_type=req.headers.get("Content-Type", ""),
                )
                res.refresh_from_db()

            # When retrying, append to the file
            mode = "wb" if retries == 0 else "ab"
            with res.open(mode=mode) as f_out:
                # Informe the caller about the current state
                Resource.objects.filter(pk=res.pk).update(
                    state=Resource.STATE_DOWNLOADING
                )
                res.refresh_from_db()

                # variables to log progress
                last_logged_value = 0
                start = time.time()

                force_retry = False
                try:
                    # Loop on the data
                    iterator = req.iter_content(
                        chunk_size=settings.DOWNLOAD_CHUNK_SIZE, decode_unicode=False
                    )
                    for data in iterator:
                        size += f_out.write(data)

                        if res.content_length:
                            percent = math.floor(size / float(res.content_length) * 100)
                            if percent >= last_logged_value + 5:
                                last_logged_value = percent
                                LOG.info(
                                    "progress %3d%% (%dMB)",
                                    percent,
                                    int(size / (1024 * 1024)),
                                )
                        else:
                            if size >= last_logged_value + 25 * 1024 * 1024:
                                last_logged_value = size
                                LOG.info("progress %dMB", int(size / (1024 * 1024)))
                except requests.RequestException as exc:
                    LOG.error("Unable to fetch '%s'", url)
                    LOG.exception(exc)
                    force_retry = True

                # Log the speed
                end = time.time()
                speed = 0.0
                with contextlib.suppress(ZeroDivisionError):
                    speed = round(size / (1024 * 1024 * (end - start)), 2)
                LOG.info(
                    "%dMB downloaded in %0.2fs (%0.2fMB/s)",
                    size / (1024 * 1024),
                    round(end - start, 2),
                    speed,
                )
                Resource.objects.filter(pk=res.pk).update(downloaded_speed=speed)
            # Retry if kisscache was unable to download the full file
            if not force_retry:
                if not res.content_length:
                    break
                if res.content_length == size:
                    break

            LOG.warning(
                "The total size (%d) is not equal to the Content-Length (%d)",
                size,
                res.content_length,
            )
            LOG.warning("Retrying (%d/%d) after 5 seconds", retries, max_retries)
            time.sleep(5)
            retries += 1

    except Exception as exc:
        LOG.error("Unable to fetch '%s'", url)
        LOG.exception(exc)
        Resource.objects.filter(pk=res.pk).update(
            state=Resource.STATE_FINISHED, status_code=504
        )
        Statistic.failures(1)
        return

    # Check or save the size
    if res.content_length:
        if res.content_length != size:
            LOG.error(
                "The total size (%d) is not equal to the Content-Length (%d)",
                size,
                res.content_length,
            )
            # Set the status_code to 502 so it will be removed soon
            Resource.objects.filter(pk=res.pk).update(
                state=Resource.STATE_FINISHED, status_code=504
            )
            Statistic.download(size)
            Statistic.failures(1)
    else:
        Resource.objects.filter(pk=res.pk).update(content_length=size)

    # Update the statistics
    Statistic.download(size)
    Statistic.successes(1)

    # Mark the task as done
    Resource.objects.filter(pk=res.pk).update(state=Resource.STATE_FINISHED)


@shared_task(ignore_result=True)
def expire():
    # A fetch task that died before starting leaves its resource scheduled
    # forever: mark it as failed so it is removed below.
    stale = timezone.now() - timedelta(seconds=settings.RESOURCE_SCHEDULED_TIMEOUT)
    for res in Resource.objects.filter(
        state=Resource.STATE_SCHEDULED, created_at__lt=stale
    ):
        LOG.warning("Failing stale scheduled resource '%s'", res.url)
        Resource.objects.filter(pk=res.pk, state=Resource.STATE_SCHEDULED).update(
            state=Resource.STATE_FINISHED, status_code=504
        )

    # A fetch task killed while downloading (worker restart, OOM...) leaves its
    # resource downloading forever and clients would wait for data that never
    # comes: fail it once the partial file has not grown for a while.
    stalled = timezone.now().timestamp() - settings.RESOURCE_DOWNLOADING_TIMEOUT
    for res in Resource.objects.filter(state=Resource.STATE_DOWNLOADING):
        try:
            last_write = pathlib.Path(res.fullpath).stat().st_mtime
        except OSError:
            last_write = res.created_at.timestamp()
        if last_write >= stalled:
            continue
        LOG.warning("Failing stalled downloading resource '%s'", res.url)
        Resource.objects.filter(pk=res.pk, state=Resource.STATE_DOWNLOADING).update(
            state=Resource.STATE_FINISHED, status_code=504
        )

    LOG.info("Removing failed resources")
    query = Resource.objects.filter(state=Resource.STATE_FINISHED)
    for res in query.exclude(status_code=200):
        LOG.info("* '%s'", res.url)
        res.delete()
    LOG.info("done")

    LOG.info("Expiring resources")
    for res in Resource.objects.filter(state=Resource.STATE_FINISHED):
        if res.created_at + timedelta(seconds=res.ttl) < timezone.now():
            LOG.info("* '%s'", res.url)
            res.delete()
    LOG.info("done")

    LOG.info("Checking quota usage")
    limit = settings.RESOURCE_QUOTA * settings.RESOURCE_QUOTA_AUTO_CLEAN / 100
    if Resource.total_size() > limit:
        LOG.info(
            "* Cleaning by last usage (%s > %s)",
            filesizeformat(Resource.total_size()),
            filesizeformat(limit),
        )
        last_usage_limit = timezone.now() - timedelta(
            seconds=settings.RESOURCE_QUOTA_AUTO_CLEAN_DELAY
        )
        while Resource.total_size() > limit:
            try:
                q = Resource.objects.filter(state=Resource.STATE_FINISHED)
                q = q.filter(last_usage__lt=last_usage_limit)
                res = q.order_by("last_usage")[0]
                LOG.info("  - %s: '%s'", filesizeformat(res.content_length), res.url)
                res.delete()
            except IndexError:
                LOG.info("* No more resources to clean")
                break
    LOG.info("* Usage: %s", filesizeformat(Resource.total_size()))

    limit = timezone.now() - timedelta(days=settings.FETCH_LOG_RETENTION_DAYS)
    FetchLog.objects.filter(started_at__lt=limit).delete()
    LOG.info("done")
