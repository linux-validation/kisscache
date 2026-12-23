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
import os
import pathlib
import re
import requests
import threading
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

# Read size used by each segment of a segmented download
SEGMENT_READ_SIZE = 256 * 1024


class RangeError(Exception):
    pass


def if_range(headers):
    """Return the validator to send in If-Range, if the remote gave one"""
    etag = headers.get("ETag")
    # If-Range only accepts strong ETags
    if etag and not etag.startswith("W/"):
        return etag
    return headers.get("Last-Modified")


def content_range(req):
    """Parse a 'bytes <first>-<last>/<total>' Content-Range header"""
    m = re.fullmatch(
        r"bytes (\d+)-(\d+)/(\d+)", req.headers.get("Content-Range", "").strip()
    )
    return tuple(int(v) for v in m.groups()) if m else None


def range_headers(headers, validator, first, last=""):
    headers = {**headers, "Range": f"bytes={first}-{last}"}
    if validator:
        headers["If-Range"] = validator
    return headers


def segments_count(length):
    """Number of connections to use for a resource of this length"""
    if not length or length < settings.DOWNLOAD_SEGMENTED_MIN_SIZE:
        return 1
    return max(
        1,
        min(
            settings.DOWNLOAD_CONCURRENCY, length // settings.DOWNLOAD_MIN_SEGMENT_SIZE
        ),
    )


def probe_range(url, headers, validator, length):
    """Check that the remote answers a range request with a valid 206"""
    try:
        req = requests_retry().get(
            url,
            stream=True,
            headers=range_headers(headers, validator, 0, 0),
            timeout=settings.DOWNLOAD_TIMEOUT,
        )
    except requests.RequestException:
        return False
    try:
        return req.status_code == 206 and content_range(req) == (0, 0, length)
    finally:
        req.close()


def fetch_segmented(res, first_req, headers, validator, workers):
    """
    Download res with parallel range requests, writing each range in place.

    The resource is split into ranges handed out in order to the workers, so the
    contiguous prefix grows steadily. It is persisted as res.downloaded_bytes
    for streaming clients, which never read past it. first_req, the response to
    the initial GET, is used for the first range. Returns the downloaded size.
    """
    length = res.content_length
    chunk = max(settings.DOWNLOAD_MIN_SEGMENT_SIZE, -(-length // (workers * 4)))
    ranges = [(s, min(s + chunk, length)) for s in range(0, length, chunk)]
    done = [0] * len(ranges)
    todo = list(range(1, len(ranges)))
    lock = threading.Lock()
    stop = threading.Event()
    errors = []

    fd = os.open(res.fullpath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666)

    def fetch_range(session, index, req):
        start, end = ranges[index]
        attempts = 0
        while not stop.is_set():
            offset = start + done[index]
            if offset >= end:
                return
            try:
                if req is None:
                    try:
                        req = session.get(
                            res.url,
                            stream=True,
                            headers=range_headers(headers, validator, offset, end - 1),
                            timeout=(
                                settings.DOWNLOAD_TIMEOUT,
                                settings.DOWNLOAD_RANGE_READ_TIMEOUT,
                            ),
                        )
                    except requests.RequestException as exc:
                        # Already retried by urllib3: fail like a single
                        # stream would rather than hammer the remote again
                        raise RangeError(f"range {offset}-{end - 1}: {exc}") from exc
                    # A 200 means the remote changed (If-Range) or ignores ranges
                    if req.status_code != 206 or content_range(req) != (
                        offset,
                        end - 1,
                        length,
                    ):
                        raise RangeError(
                            f"range {offset}-{end - 1} returned {req.status_code}"
                            f" ({req.headers.get('Content-Range')})"
                        )
                for data in req.iter_content(
                    chunk_size=SEGMENT_READ_SIZE, decode_unicode=False
                ):
                    view = memoryview(data)[: end - offset]
                    while view:
                        written = os.pwrite(fd, view, offset)
                        view = view[written:]
                        offset += written
                    done[index] = offset - start
                    if offset >= end or stop.is_set():
                        break
            except requests.RequestException as exc:
                LOG.warning("Range %d-%d interrupted: %s", offset, end - 1, exc)
            finally:
                if req is not None:
                    req.close()
                req = None
            if offset < end and not stop.is_set():
                attempts += 1
                if attempts >= settings.RESOURCE_PARTIAL_DOWLOAD_RETRIES:
                    raise RangeError(f"range {offset}-{end - 1} incomplete")
                LOG.warning(
                    "Retrying range %d-%d (%d/%d) after 5 seconds",
                    offset,
                    end - 1,
                    attempts,
                    settings.RESOURCE_PARTIAL_DOWLOAD_RETRIES,
                )
                time.sleep(5)

    def worker(req=None):
        session = requests_retry()
        try:
            if req is not None:
                fetch_range(session, 0, req)
            while not stop.is_set():
                with lock:
                    if not todo:
                        return
                    index = todo.pop(0)
                fetch_range(session, index, None)
        except Exception as exc:
            errors.append(exc)
            stop.set()
        finally:
            if req is not None:
                req.close()

    def watermark():
        mark = 0
        for (start, end), got in zip(ranges, done):
            mark = start + got
            if mark < end:
                break
        return mark

    LOG.info("Downloading in %d ranges over %d connections", len(ranges), workers)
    # Streaming clients only read up to the watermark from now on
    Resource.objects.filter(pk=res.pk).update(
        downloaded_bytes=0, state=Resource.STATE_DOWNLOADING
    )
    start = time.time()
    threads = [
        threading.Thread(target=worker, args=(first_req if i == 0 else None,))
        for i in range(workers)
    ]
    try:
        for t in threads:
            t.start()
        published = 0
        last_logged_value = 0
        while any(t.is_alive() for t in threads):
            if stop.wait(settings.DOWNLOAD_WATERMARK_INTERVAL):
                break
            mark = watermark()
            if mark != published:
                Resource.objects.filter(pk=res.pk).update(downloaded_bytes=mark)
                published = mark
            percent = math.floor(sum(done) / float(length) * 100)
            if percent >= last_logged_value + 5:
                last_logged_value = percent
                LOG.info(
                    "progress %3d%% (%dMB)", percent, int(sum(done) / (1024 * 1024))
                )
    finally:
        stop.set()
        for t in threads:
            t.join()
        os.close(fd)

    size = sum(done)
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
    if errors:
        raise errors[0]
    Resource.objects.filter(pk=res.pk).update(downloaded_bytes=watermark())
    return size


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
        LOG.error("Unable to create the directory '%s'", str(base / res.path))
        LOG.exception(exc)
        Resource.objects.filter(pk=res.pk).update(
            state=Resource.STATE_FINISHED, status_code=500
        )
        Statistic.failures(1)
        return

    # Keep track of the total amount of data
    size = 0
    retries = 0
    validator = None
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
                headers = {**headers, **extra_headers}
                if size:
                    headers = range_headers(headers, validator, size)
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
            # and the range should start where the file stops (a 200 also
            # means that the remote changed since, see If-Range)
            if retries > 0 and size:
                cr = content_range(req)
                total = res.content_length or (cr[2] if cr else None)
                if req.status_code != 206:
                    LOG.error("Unable to issue range requests when retrying")
                    req.status_code = 502
                elif not cr or cr[0] != size or cr[2] != total:
                    LOG.error(
                        "Wrong Content-Range when retrying: %s",
                        req.headers.get("Content-Range"),
                    )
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
                validator = if_range(req.headers)

                workers = segments_count(res.content_length)
                # Without a validator a remote change between two ranges could
                # not be detected, and range offsets are meaningless on an
                # encoded body: keep a single stream then.
                encoding = req.headers.get("Content-Encoding", "identity").lower()
                if workers > 1 and (not validator or encoding != "identity"):
                    LOG.info("Not segmenting: no validator or encoded content")
                    workers = 1
                if workers > 1 and probe_range(
                    res.url, headers, validator, res.content_length
                ):
                    try:
                        size = fetch_segmented(res, req, headers, validator, workers)
                    except RangeError as exc:
                        LOG.error("Unable to fetch '%s': %s", url, exc)
                        Resource.objects.filter(pk=res.pk).update(
                            state=Resource.STATE_FINISHED, status_code=502
                        )
                        Statistic.failures(1)
                        return
                    break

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
