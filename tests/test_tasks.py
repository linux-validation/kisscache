# vim: set ts=4
#
# Copyright 2019 Linaro Limited
#
# Author: Rémi Duraffort <remi.duraffort@linaro.org>
#
# SPDX-License-Identifier: MIT

from datetime import timedelta
import logging
import os
import pytest
import requests

from celery.exceptions import Retry
from django.db import OperationalError
from django.utils import timezone

from kiss_cache.__about__ import __version__
from kiss_cache.models import FetchLog, Resource, Statistic
from kiss_cache.tasks import expire, fetch


def test_fetch(caplog, db, mocker, settings, tmpdir):
    caplog.set_level(logging.DEBUG)
    settings.DOWNLOAD_PATH = str(tmpdir)

    Resource.objects.create(url="https://example.com")

    class Response:
        status_code = 200
        headers = {"Content-Length": 10, "Content-Type": "text/html; charset=UTF-8"}

        def iter_content(self, chunk_size, decode_unicode):
            assert chunk_size == settings.DOWNLOAD_CHUNK_SIZE
            assert decode_unicode is False
            return [b"h", b"e", b"l", b"l", b"o", b" ", b"w", b"o", b"r", b"l"]

        def close(self):
            pass

    class RequestRetry:
        def get(self, url, stream, headers, timeout):
            assert url == "https://example.com"
            assert stream is True
            assert headers == {
                "Accept-Encoding": "",
                "User-Agent": f"KissCache/{__version__}",
            }
            assert timeout == settings.DOWNLOAD_TIMEOUT
            return Response()

    def requests_retry():
        return RequestRetry()

    mocker.patch("kiss_cache.tasks.requests_retry", requests_retry)
    mocker.patch("time.time", lambda: 0)

    fetch("https://example.com")
    assert (
        tmpdir / "10/0680ad546ce6a577f42f52df33b4cfdca756859e664b8d7de329b150d09ce9"
    ).read_text(encoding="utf-8") == "hello worl"
    res = Resource.objects.get(url="https://example.com")
    assert res.state == Resource.STATE_FINISHED
    assert res.content_type == "text/html; charset=UTF-8"
    assert res.content_length == 10
    assert Statistic.objects.get(stat=Statistic.STAT_DOWNLOAD).value == 10
    assert caplog.record_tuples == [
        ("kiss_cache.tasks", 20, "Fetching 'https://example.com'"),
        ("kiss_cache.tasks", 20, "progress  10% (0MB)"),
        ("kiss_cache.tasks", 20, "progress  20% (0MB)"),
        ("kiss_cache.tasks", 20, "progress  30% (0MB)"),
        ("kiss_cache.tasks", 20, "progress  40% (0MB)"),
        ("kiss_cache.tasks", 20, "progress  50% (0MB)"),
        ("kiss_cache.tasks", 20, "progress  60% (0MB)"),
        ("kiss_cache.tasks", 20, "progress  70% (0MB)"),
        ("kiss_cache.tasks", 20, "progress  80% (0MB)"),
        ("kiss_cache.tasks", 20, "progress  90% (0MB)"),
        ("kiss_cache.tasks", 20, "progress 100% (0MB)"),
        ("kiss_cache.tasks", 20, "0MB downloaded in 0.00s (0.00MB/s)"),
        (
            "kiss_cache.tasks",
            20,
            "fetch origin=example.com status=200 size=10 duration=0.00 first_byte=0.00 attempts=1 speed=0.00",
        ),
    ]


def test_fetch_no_content_length(caplog, db, mocker, settings, tmpdir):
    caplog.set_level(logging.DEBUG)
    settings.DOWNLOAD_PATH = str(tmpdir)

    Resource.objects.create(url="https://example.com")

    class Response:
        status_code = 200
        headers = {"Content-Type": "text/html; charset=UTF-8"}

        def iter_content(self, chunk_size, decode_unicode):
            assert chunk_size == settings.DOWNLOAD_CHUNK_SIZE
            assert decode_unicode is False
            return [b"h", b"e", b"l", b"l", b"o", b" ", b"w", b"o", b"r", b"l"]

        def close(self):
            pass

    class RequestRetry:
        def get(self, url, stream, headers, timeout):
            assert url == "https://example.com"
            assert stream is True
            assert headers == {
                "Accept-Encoding": "",
                "User-Agent": f"KissCache/{__version__}",
            }
            assert timeout == settings.DOWNLOAD_TIMEOUT
            return Response()

    def requests_retry():
        return RequestRetry()

    mocker.patch("kiss_cache.tasks.requests_retry", requests_retry)
    mocker.patch("time.time", lambda: 0)

    fetch("https://example.com")
    assert (
        tmpdir / "10/0680ad546ce6a577f42f52df33b4cfdca756859e664b8d7de329b150d09ce9"
    ).read_text(encoding="utf-8") == "hello worl"
    res = Resource.objects.get(url="https://example.com")
    assert res.state == Resource.STATE_FINISHED
    assert res.content_type == "text/html; charset=UTF-8"
    assert res.content_length == 10
    assert Statistic.objects.get(stat=Statistic.STAT_DOWNLOAD).value == 10
    assert caplog.record_tuples == [
        ("kiss_cache.tasks", 20, "Fetching 'https://example.com'"),
        ("kiss_cache.tasks", 20, "0MB downloaded in 0.00s (0.00MB/s)"),
        (
            "kiss_cache.tasks",
            20,
            "fetch origin=example.com status=200 size=10 duration=0.00 first_byte=0.00 attempts=1 speed=0.00",
        ),
    ]


def test_fetch_errors(caplog, db, mocker, settings, tmpdir):
    caplog.set_level(logging.DEBUG)

    # db object does not exist
    fetch("https://example.com")
    assert caplog.record_tuples == [
        ("kiss_cache.tasks", 20, "Fetching 'https://example.com'"),
        (
            "kiss_cache.tasks",
            40,
            "Resource db object does not exist for 'https://example.com'",
        ),
    ]

    # Unable to create the directoiry
    def raising_mkdir(path, mode, parents, exist_ok):
        assert str(path) == "/var/cache/kiss-cache/10"
        assert mode == 0o755
        assert parents is True
        assert exist_ok is True
        raise PermissionError("Permission denied")

    Resource.objects.create(url="https://example.com")
    mocker.patch("pathlib.Path.mkdir", raising_mkdir)
    fetch("https://example.com")
    assert (
        Resource.objects.get(url="https://example.com").state == Resource.STATE_FINISHED
    )
    assert Resource.objects.get(url="https://example.com").status_code == 500
    assert caplog.record_tuples == [
        ("kiss_cache.tasks", 20, "Fetching 'https://example.com'"),
        (
            "kiss_cache.tasks",
            40,
            "Resource db object does not exist for 'https://example.com'",
        ),
        ("kiss_cache.tasks", 20, "Fetching 'https://example.com'"),
        (
            "kiss_cache.tasks",
            40,
            "Unable to create the directory '/var/cache/kiss-cache/10/0680ad546ce6a577f42f52df33b4cfdca756859e664b8d7de329b150d09ce9'",
        ),
        ("kiss_cache.tasks", 40, "Permission denied"),
        (
            "kiss_cache.tasks",
            20,
            "fetch origin=example.com status=500 size=0 duration=0.00 first_byte=- attempts=0 speed=0.00",
        ),
    ]
    assert FetchLog.objects.count() == 1


def test_fetch_errors_2(caplog, db, mocker, settings, tmpdir):
    caplog.set_level(logging.DEBUG)

    # Unable to download
    Resource.objects.create(url="https://example.com")
    settings.DOWNLOAD_PATH = str(tmpdir)

    class RequestRetry:
        def get(self, url, stream, headers, timeout):
            assert url == "https://example.com"
            assert stream is True
            assert headers == {
                "Accept-Encoding": "",
                "User-Agent": f"KissCache/{__version__}",
            }
            assert timeout == settings.DOWNLOAD_TIMEOUT
            raise requests.RequestException("Unable to download 'https://example.com'")

    def requests_retry():
        return RequestRetry()

    mocker.patch("kiss_cache.tasks.requests_retry", requests_retry)
    fetch("https://example.com")

    assert (
        Resource.objects.get(url="https://example.com").state == Resource.STATE_FINISHED
    )
    assert Resource.objects.get(url="https://example.com").status_code == 502
    assert caplog.record_tuples == [
        ("kiss_cache.tasks", 20, "Fetching 'https://example.com'"),
        ("kiss_cache.tasks", 40, "Unable to connect to 'https://example.com'"),
        ("kiss_cache.tasks", 40, "Unable to download 'https://example.com'"),
        (
            "kiss_cache.tasks",
            20,
            "fetch origin=example.com status=502 size=0 duration=0.00 first_byte=- attempts=1 speed=0.00",
        ),
    ]


def test_fetch_errors_3(caplog, db, mocker, settings, tmpdir):
    caplog.set_level(logging.DEBUG)

    # Unable to download
    Resource.objects.create(url="https://example.com")
    settings.DOWNLOAD_PATH = str(tmpdir)

    class Response:
        status_code = 404

        def close(self):
            pass

    class RequestRetry:
        def get(self, url, stream, headers, timeout):
            assert url == "https://example.com"
            assert stream is True
            assert headers == {
                "Accept-Encoding": "",
                "User-Agent": f"KissCache/{__version__}",
            }
            assert timeout == settings.DOWNLOAD_TIMEOUT
            return Response()

    def requests_retry():
        return RequestRetry()

    mocker.patch("kiss_cache.tasks.requests_retry", requests_retry)
    fetch("https://example.com")

    assert (
        Resource.objects.get(url="https://example.com").state == Resource.STATE_FINISHED
    )
    assert Resource.objects.get(url="https://example.com").status_code == 404
    assert caplog.record_tuples == [
        ("kiss_cache.tasks", 20, "Fetching 'https://example.com'"),
        ("kiss_cache.tasks", 40, "'https://example.com' returned 404"),
        (
            "kiss_cache.tasks",
            20,
            "fetch origin=example.com status=404 size=0 duration=0.00 first_byte=0.00 attempts=1 speed=0.00",
        ),
    ]


def test_expire(caplog, db, mocker, settings, tmpdir):
    now = timezone.now()
    mocker.patch("django.utils.timezone.now", lambda: now)

    caplog.set_level(logging.DEBUG)
    settings.DOWNLOAD_PATH = str(tmpdir)
    settings.RESOURCE_QUOTA = 60
    settings.RESOURCE_SCHEDULED_TIMEOUT = 2 * 24 * 3600

    res = Resource.objects.create(
        url="https://example.com/rootfs.xz", content_length=10, status_code=200
    )
    res.created_at = now - timedelta(days=1, seconds=1)
    res.save()

    res = Resource.objects.create(
        url="https://example.com/nfsrootfs.tar.gz",
        content_length=10,
        created_at=now - timedelta(days=1, seconds=1),
        state=Resource.STATE_FINISHED,
        status_code=200,
    )
    res.created_at = now - timedelta(days=1, seconds=1)
    res.save()

    Resource.objects.create(
        url="https://example.com/kernel",
        content_length=20,
        state=Resource.STATE_FINISHED,
        status_code=200,
    )

    Resource.objects.create(
        url="https://example.com/ramdisk",
        content_length=30,
        state=Resource.STATE_FINISHED,
        last_usage=now
        - timedelta(seconds=settings.RESOURCE_QUOTA_AUTO_CLEAN_DELAY + 10),
        status_code=200,
    )

    Resource.objects.create(
        url="https://example.com/rootfs.img.gz",
        content_length=40,
        state=Resource.STATE_FINISHED,
        status_code=200,
    )

    # A failed resource to drop
    Resource.objects.create(
        url="https://example.com/rootfs.img.bz2",
        content_length=40,
        state=Resource.STATE_FINISHED,
        status_code=404,
    )

    assert Resource.total_size() == 150
    expire()

    assert (
        Resource.objects.filter(url="https://example.com/nfsrootfs.tar.gz").count() == 0
    )
    assert Resource.objects.filter(url="https://example.com/ramdisk").count() == 0
    assert caplog.record_tuples == [
        ("kiss_cache.tasks", 20, "Removing failed resources"),
        ("kiss_cache.tasks", 20, "* 'https://example.com/rootfs.img.bz2'"),
        ("kiss_cache.tasks", 20, "done"),
        ("kiss_cache.tasks", 20, "Expiring resources"),
        ("kiss_cache.tasks", 20, "* 'https://example.com/nfsrootfs.tar.gz'"),
        ("kiss_cache.tasks", 20, "done"),
        ("kiss_cache.tasks", 20, "Checking quota usage"),
        (
            "kiss_cache.tasks",
            20,
            "* Cleaning by last usage (100\xa0bytes > 45\xa0bytes)",
        ),
        ("kiss_cache.tasks", 20, "  - 30\xa0bytes: 'https://example.com/ramdisk'"),
        ("kiss_cache.tasks", 20, "* No more resources to clean"),
        ("kiss_cache.tasks", 20, "* Usage: 70\xa0bytes"),
        ("kiss_cache.tasks", 20, "done"),
    ]


def test_fetch_db_error(db, mocker):
    mocker.patch(
        "kiss_cache.models.Resource.objects.get",
        side_effect=OperationalError("too many clients already"),
    )
    with pytest.raises(Retry):
        fetch.apply(args=("https://example.com",), throw=True)


def test_expire_stale_scheduled(caplog, db, mocker, settings, tmpdir):
    now = timezone.now()
    mocker.patch("django.utils.timezone.now", lambda: now)
    settings.DOWNLOAD_PATH = str(tmpdir)
    settings.RESOURCE_SCHEDULED_TIMEOUT = 3600

    res = Resource.objects.create(url="https://example.com/stale")
    res.created_at = now - timedelta(seconds=3601)
    res.save()
    Resource.objects.create(url="https://example.com/fresh")

    expire()

    assert Resource.objects.filter(url="https://example.com/stale").count() == 0
    assert (
        Resource.objects.get(url="https://example.com/fresh").state
        == Resource.STATE_SCHEDULED
    )
    assert (
        "kiss_cache.tasks",
        30,
        "Failing stale scheduled resource 'https://example.com/stale'",
    ) in caplog.record_tuples


def test_expire_stalled_downloading(caplog, db, mocker, settings, tmpdir):
    now = timezone.now()
    mocker.patch("django.utils.timezone.now", lambda: now)
    settings.DOWNLOAD_PATH = str(tmpdir)
    settings.RESOURCE_DOWNLOADING_TIMEOUT = 3600

    stalled = Resource.objects.create(
        url="https://example.com/stalled", state=Resource.STATE_DOWNLOADING
    )
    (tmpdir / stalled.path).dirpath().ensure(dir=True)
    (tmpdir / stalled.path).write("partial")
    old = (now - timedelta(seconds=3601)).timestamp()
    os.utime(stalled.fullpath, (old, old))

    active = Resource.objects.create(
        url="https://example.com/active", state=Resource.STATE_DOWNLOADING
    )
    (tmpdir / active.path).dirpath().ensure(dir=True)
    (tmpdir / active.path).write("partial")
    os.utime(active.fullpath, (now.timestamp(), now.timestamp()))

    # No file yet: fall back to the creation date
    missing = Resource.objects.create(
        url="https://example.com/missing", state=Resource.STATE_DOWNLOADING
    )
    missing.created_at = now - timedelta(seconds=3601)
    missing.save()

    expire()

    assert Resource.objects.filter(url="https://example.com/stalled").count() == 0
    assert Resource.objects.filter(url="https://example.com/missing").count() == 0
    assert (
        Resource.objects.get(url="https://example.com/active").state
        == Resource.STATE_DOWNLOADING
    )
    assert (
        "kiss_cache.tasks",
        30,
        "Failing stalled downloading resource 'https://example.com/stalled'",
    ) in caplog.record_tuples


def test_fetch_log(db, mocker, settings, tmpdir):
    settings.DOWNLOAD_PATH = str(tmpdir)
    Resource.objects.create(url="https://example.com/artifacts/file.img?token=x")

    class Response:
        def __init__(self, status_code, headers, data, reset):
            self.reset = reset
            self.status_code = status_code
            self.headers = headers
            self.data = data

        def iter_content(self, chunk_size, decode_unicode):
            yield from self.data
            if self.reset:
                raise requests.ConnectionError("reset")

        def close(self):
            pass

    responses = [
        Response(200, {"Content-Length": 10}, [b"hello"], True),
        Response(
            206,
            {"Content-Length": 5, "Content-Range": "bytes 5-9/10"},
            [b" worl"],
            False,
        ),
    ]

    class RequestRetry:
        def get(self, url, stream, headers, timeout):
            return responses.pop(0)

    clock = iter(range(100))
    mocker.patch("kiss_cache.tasks.requests_retry", RequestRetry)
    mocker.patch("kiss_cache.tasks.time.time", lambda: next(clock))
    mocker.patch("kiss_cache.tasks.time.sleep")

    fetch("https://example.com/artifacts/file.img?token=x")
    entry = FetchLog.objects.get()
    assert entry.origin == "example.com/artifacts"
    assert entry.status_code == 200
    assert entry.size == 10
    assert entry.attempts == 2
    assert entry.first_byte == 1
    assert entry.duration > 0


def test_fetch_log_db_error(caplog, db, mocker):
    Resource.objects.create(url="https://example.com")
    mocker.patch("kiss_cache.tasks.download")
    mocker.patch(
        "kiss_cache.models.FetchLog.save", side_effect=OperationalError("down")
    )
    fetch("https://example.com")
    assert ("kiss_cache.tasks", 30, "Unable to save the fetch log: down") in (
        caplog.record_tuples
    )


def test_expire_fetch_logs(db, settings):
    now = timezone.now()
    for days in (1, settings.FETCH_LOG_RETENTION_DAYS + 1):
        FetchLog.objects.create(
            started_at=now - timedelta(days=days),
            origin="example.com",
            size=1,
            duration=1,
            attempts=1,
            status_code=200,
        )
    expire()
    assert FetchLog.objects.count() == 1
    assert FetchLog.objects.get().started_at == now - timedelta(days=1)
