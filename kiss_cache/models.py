# vim: set ts=4
#
# Copyright 2019 Linaro Limited
# Copyright 2024 NXP
#
# Author: Rémi Duraffort <remi.duraffort@linaro.org>
# Author: Andy Sabathier <andy.sabathier@nxp.com>
#
# SPDX-License-Identifier: MIT

import contextlib
import hashlib
import json
import pathlib
import time
import re
from urllib.parse import urlsplit

from django.db import models
from django.db.models import F
from django.db.models.aggregates import Sum
from django.conf import settings


class Resource(models.Model):
    url = models.URLField(max_length=4096)
    created_at = models.DateTimeField(auto_now_add=True)
    ttl = models.IntegerField(default=60 * 60 * 24)
    content_length = models.BigIntegerField(blank=True, null=True)
    content_type = models.CharField(max_length=256, blank=True)
    last_usage = models.DateTimeField(blank=True, null=True)
    usage = models.IntegerField(default=0)
    downloaded_speed = models.FloatField(default=0)
    # A resource is uniquely identified by its url *and* the headers used to
    # fetch it: the same url fetched with different credentials is a different
    # resource with its own cached file. Only a hash of the headers is stored,
    # never the credentials themselves. An empty string means "no headers".
    headers_hash = models.CharField(max_length=64, default="", blank=True)
    # Segmented downloads write the file out of order. This is the length of
    # the contiguous prefix already written, the only part safe to stream.
    # None for plain downloads, where the file only ever grows in order.
    downloaded_bytes = models.BigIntegerField(blank=True, null=True)

    STATE_SCHEDULED, STATE_DOWNLOADING, STATE_FINISHED = range(3)
    STATE_CHOICES = (
        (STATE_SCHEDULED, "Scheduled"),
        (STATE_DOWNLOADING, "Downloading"),
        (STATE_FINISHED, "Finished"),
    )
    state = models.IntegerField(choices=STATE_CHOICES, default=STATE_SCHEDULED)
    status_code = models.IntegerField(default=0)

    class Meta:
        unique_together = (("url", "headers_hash"),)

    @staticmethod
    def hash_headers(headers):
        """
        Compute a stable cache-key hash for a set of request headers.

        Header names are case-insensitive, so they are lower-cased before
        hashing; values are kept as-is. An empty set of headers hashes to the
        empty string so that unauthenticated resources keep their original path.
        """
        if not headers:
            return ""
        canonical = {name.lower(): value for name, value in headers.items()}
        blob = json.dumps(canonical, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    @property
    def fullpath(self):
        return str(pathlib.Path(settings.DOWNLOAD_PATH) / self.path)

    @property
    def path(self):
        """Compute the path of the local file"""
        # TODO: take created_at into account
        m = hashlib.sha256()
        m.update(self.url.encode("utf-8"))
        # Resources fetched with headers get a distinct file. Resources without
        # headers keep hashing the url alone, so their path is unchanged.
        if self.headers_hash:
            m.update(self.headers_hash.encode("utf-8"))
        data = m.hexdigest()
        return str(pathlib.Path(data[0:2]) / data[2:])

    @classmethod
    def parse_ttl(cls, val):
        """
        Parse the TTL (Time To Live)

        The TTL should be of the form <integer><unit>.
        Accepted units are "dhms" for days, hours, minutes and seconds.
        """
        if val.endswith("d"):
            ttl = int(val[:-1]) * 60 * 60 * 24
        elif val.endswith("h"):
            ttl = int(val[:-1]) * 60 * 60
        elif val.endswith("m"):
            ttl = int(val[:-1]) * 60
        elif val.endswith("s"):
            ttl = int(val[:-1])
        else:
            raise NotImplementedError("Unknown TTL value")

        if ttl <= 0:
            raise Exception("The TTL should be positive")
        return ttl

    @classmethod
    def total_size(cls):
        """Compute the sum of the size of all Resources"""
        size = cls.objects.aggregate(size=Sum("content_length"))["size"]
        return 0 if size is None else size

    @classmethod
    def total_usage(cls):
        usage = cls.objects.aggregate(usage=Sum("usage"))["usage"]
        return 0 if usage is None else usage

    @classmethod
    def is_over_quota(cls):
        """Returns True if the quota is already fully used"""
        if settings.RESOURCE_QUOTA <= 0:
            return False
        return bool(cls.total_size() >= settings.RESOURCE_QUOTA)

    def progress(self):
        """Return a string with the download progress"""
        size = 0
        with contextlib.suppress(Exception):
            size = (pathlib.Path(settings.DOWNLOAD_PATH) / self.path).stat().st_size
        if self.downloaded_bytes is not None:
            size = self.downloaded_bytes
        max_size = self.content_length
        with contextlib.suppress(Exception):
            return int(size / max_size * 100)
        return "??"

    def open(self, mode, buffering=-1):
        """Open the underlying file and return the file object"""
        return (pathlib.Path(settings.DOWNLOAD_PATH) / self.path).open(
            mode, buffering=buffering
        )

    def _read(self, f_in, offset):
        """Read the next data available to stream, starting at offset"""
        if self.downloaded_bytes is None:
            return f_in.read()
        # Never read past the contiguous prefix: the rest may still be holes
        return f_in.read(max(0, min(self.downloaded_bytes - offset, 16 * 1024 * 1024)))

    def stream(self):
        """
        Stream the resource while it's being downloaded.

        While the content is streamed, the number of bytes send is counted.
        If the resource is deleted, the function will continue to stream the
        content anyway. If the final count of byte is the same as content_length then
        the file was fully streamed correctly.
        This allow to delete resources while they are in use and in STATE_FINISHED.
        """
        current_length = 0
        deleted = False

        # The underlying file is opened. Even if the resource is removed, the
        # file won't be removed by the OS until the file descriptor is removed.
        # Unbuffered: a read-ahead could pick up holes past downloaded_bytes
        with self.open("rb", buffering=0) as f_in:
            while self.state != Resource.STATE_FINISHED:
                # Send as most data as possible
                data = self._read(f_in, current_length)
                while data:
                    current_length += len(data)
                    yield data
                    data = self._read(f_in, current_length)

                # Refresh from database
                try:
                    time.sleep(1)
                    self.refresh_from_db()
                except Resource.DoesNotExist:
                    # The object was removed from the db
                    # Continue to stream the data
                    self.state = Resource.STATE_FINISHED
                    deleted = True

            # Send the remaining data
            data = self._read(f_in, current_length)
            while data:
                current_length += len(data)
                yield data
                data = self._read(f_in, current_length)

            # Check the length of the content
            if self.content_length:
                if current_length != self.content_length:
                    if deleted:
                        raise Exception(
                            f"Resource was deleted and streamed length is wrong: {current_length} vs {self.content_length}"
                        )
                    else:
                        raise Exception(
                            f"Resource length streamed is wrong: {current_length} vs {self.content_length}"
                        )
            elif deleted:
                raise Exception("Resource was deleted and length is unknown")


class Statistic(models.Model):
    STAT_DOWNLOAD, STAT_UPLOAD, STAT_SUCCESSES, STAT_FAILURES, STAT_REQUESTS = range(5)
    STAT_CHOICES = (
        (STAT_DOWNLOAD, "Download"),
        (STAT_UPLOAD, "Upload"),
        (STAT_SUCCESSES, "Successes"),
        (STAT_FAILURES, "Failures"),
        (STAT_REQUESTS, "Requests"),
    )
    stat = models.IntegerField(choices=STAT_CHOICES, primary_key=True)
    value = models.BigIntegerField(default=0)

    @classmethod
    def _accessor(cls, stat, value):
        if value is None:
            return Statistic.objects.get(stat=stat).value
        Statistic.objects.filter(stat=stat).update(value=F("value") + value)

    @classmethod
    def download(cls, value=None):
        return cls._accessor(Statistic.STAT_DOWNLOAD, value)

    @classmethod
    def upload(cls, value=None):
        return cls._accessor(Statistic.STAT_UPLOAD, value)

    @classmethod
    def successes(cls, value=None):
        return cls._accessor(Statistic.STAT_SUCCESSES, value)

    @classmethod
    def failures(cls, value=None):
        return cls._accessor(Statistic.STAT_FAILURES, value)

    @classmethod
    def requests(cls, value=None):
        return cls._accessor(Statistic.STAT_REQUESTS, value)


class Mirror(models.Model):
    # regexp
    url_pattern = models.CharField(
        max_length=255, help_text="Regular expression for matching URLs"
    )

    # Field to store a list of mirror URLs, ordered by preference
    mirrors = models.TextField(help_text="Ordered list of mirror URLs")

    def __str__(self):
        return f"Mirrors for pattern: {self.url_pattern}"

    def get_preferred_mirrors(self):
        """Returns the list of mirrors in order of preference."""
        return self.mirrors.splitlines()

    def match_url(self, url):
        """Checks if a URL matches this mirror's pattern."""
        return re.match(self.url_pattern, url) is not None


class FetchLog(models.Model):
    """
    One row per download from an origin, kept after the resource itself is
    removed, to follow origin and network speed over time.
    """

    started_at = models.DateTimeField(db_index=True)
    # Host and first path segment of the url: never the query string
    origin = models.CharField(max_length=255)
    size = models.BigIntegerField(default=0)
    # Seconds, for the whole task including retries
    duration = models.FloatField(default=0)
    # Seconds until the first response headers
    first_byte = models.FloatField(blank=True, null=True)
    attempts = models.IntegerField(default=0)
    status_code = models.IntegerField(default=0)

    def __str__(self):
        return f"{self.origin} {self.started_at:%Y-%m-%d %H:%M} {self.status_code}"

    @property
    def speed(self):
        """Average speed in MiB/s"""
        if self.duration <= 0:
            return 0.0
        return self.size / (1024 * 1024) / self.duration

    @staticmethod
    def origin_of(url):
        parts = urlsplit(url)
        segments = [s for s in parts.path.split("/") if s]
        # Keep the first path segment only when it is a directory, so that
        # file names are not stored
        if len(segments) > 1:
            return f"{parts.hostname}/{segments[0]}"[:255]
        return (parts.hostname or "")[:255]
