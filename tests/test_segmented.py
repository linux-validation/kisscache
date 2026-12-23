# -*- coding: utf-8 -*-
# vim: set ts=4
#
# SPDX-License-Identifier: MIT

import errno
import hashlib
import http.server
import os
import re
import threading
import time

import types

import pytest
import requests

from kiss_cache.models import Resource
from kiss_cache.tasks import fetch, segments_count

DATA = os.urandom(1024 * 1024 + 123)
ETAG = '"v1"'


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        srv = self.server
        rng = self.headers.get("Range")
        srv.requests.append((rng, self.headers.get("If-Range")))
        if srv.hook and srv.hook(self, rng):
            return
        first, last = 0, len(DATA) - 1
        status = 200
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng or "")
        use_range = m and not srv.ignore_range
        if use_range and srv.changed and self.headers.get("If-Range") != srv.etag:
            use_range = False
        if use_range:
            status = 206
            first = int(m.group(1))
            if m.group(2):
                last = min(int(m.group(2)), last)
        body = DATA[first : last + 1]
        self.send_response(status)
        if srv.no_length:
            self.close_connection = True
        else:
            self.send_header("Content-Length", str(len(body)))
        if srv.etag:
            self.send_header("ETag", srv.etag)
        if srv.encoding:
            self.send_header("Content-Encoding", srv.encoding)
        if status == 206:
            cr_first = first + srv.shift
            self.send_header(
                "Content-Range", f"bytes {cr_first}-{last + srv.shift}/{len(DATA)}"
            )
        self.end_headers()
        # Drop the connection half way, once, for a range starting at drop_at
        # or for the plain GET
        drop = srv.drop_at is not None and status == 206 and first == srv.drop_at
        drop_full = srv.drop_full and rng is None
        if drop or drop_full:
            srv.drop_at = None
            srv.drop_full = False
            self.wfile.write(body[: len(body) // 2])
            self.wfile.flush()
            self.close_connection = True
            return
        for i in range(0, len(body), 64 * 1024):
            self.wfile.write(body[i : i + 64 * 1024])
            if srv.delay:
                time.sleep(srv.delay)


class Server(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # KissCache closes the first response early on purpose
        pass


@pytest.fixture
def server():
    srv = Server(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    srv.requests = []
    srv.ignore_range = False
    srv.changed = False
    srv.etag = ETAG
    srv.shift = 0
    srv.drop_at = None
    srv.drop_full = False
    srv.delay = 0
    srv.hook = None
    srv.no_length = False
    srv.encoding = None
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    srv.url = f"http://127.0.0.1:{srv.server_address[1]}/image.bin"
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def segmented(settings, tmpdir, mocker):
    settings.DOWNLOAD_PATH = str(tmpdir)
    settings.DOWNLOAD_CONCURRENCY = 4
    settings.DOWNLOAD_SEGMENTED_MIN_SIZE = 256 * 1024
    settings.DOWNLOAD_MIN_SEGMENT_SIZE = 64 * 1024
    settings.DOWNLOAD_WATERMARK_INTERVAL = 0.05
    settings.DOWNLOAD_RETRY = 0
    # No retry delay, without slowing down the test server
    mocker.patch(
        "kiss_cache.tasks.time",
        types.SimpleNamespace(time=time.time, sleep=lambda s: None),
    )
    return settings


def ranges(srv):
    return [r for r, _ in srv.requests if r]


def digest(res):
    with res.open("rb") as f_in:
        return hashlib.sha256(f_in.read()).hexdigest()


def test_segments_count(settings):
    settings.DOWNLOAD_CONCURRENCY = 8
    settings.DOWNLOAD_SEGMENTED_MIN_SIZE = 64 * 1024 * 1024
    settings.DOWNLOAD_MIN_SEGMENT_SIZE = 16 * 1024 * 1024
    assert segments_count(None) == 1
    assert segments_count(64 * 1024 * 1024 - 1) == 1
    assert segments_count(64 * 1024 * 1024) == 4
    assert segments_count(1024 * 1024 * 1024) == 8
    settings.DOWNLOAD_CONCURRENCY = 1
    assert segments_count(1024 * 1024 * 1024) == 1


def test_fetch_segmented(db, segmented, server):
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.state == Resource.STATE_FINISHED
    assert res.status_code == 200
    assert res.content_length == len(DATA)
    assert res.downloaded_bytes == len(DATA)
    assert digest(res) == hashlib.sha256(DATA).hexdigest()
    # One plain GET, the probe, then the remaining ranges, all with If-Range
    assert server.requests[0] == (None, None)
    assert server.requests[1] == ("bytes=0-0", ETAG)
    assert len(ranges(server)) > 4
    assert all(ifr == ETAG for r, ifr in server.requests[1:])


def test_fetch_segmented_retry(db, segmented, server):
    # 4 connections, 16 ranges
    chunk = -(-len(DATA) // 16)
    server.drop_at = 4 * chunk
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 200
    assert digest(res) == hashlib.sha256(DATA).hexdigest()
    # The interrupted range is requested again, up to the same end
    last = 5 * chunk - 1
    again = [r for r in ranges(server) if r.endswith(f"-{last}")]
    assert len(again) == 2


def test_fetch_no_range_support(db, segmented, server):
    server.ignore_range = True
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 200
    assert res.downloaded_bytes is None
    assert digest(res) == hashlib.sha256(DATA).hexdigest()
    assert ranges(server) == ["bytes=0-0"]


def test_fetch_small_resource(db, segmented, server):
    segmented.DOWNLOAD_SEGMENTED_MIN_SIZE = len(DATA) + 1
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 200
    assert res.downloaded_bytes is None
    assert ranges(server) == []


def test_fetch_segmented_disabled(db, segmented, server):
    segmented.DOWNLOAD_CONCURRENCY = 1
    Resource.objects.create(url=server.url)
    fetch(server.url)
    assert ranges(server) == []


def test_fetch_segmented_changed(db, segmented, server):
    # The remote changes after the probe: If-Range gets a full 200 back
    res = Resource.objects.create(url=server.url)
    orig = Handler.do_GET

    def do_GET(self):
        if len(self.server.requests) >= 2:
            self.server.changed = True
            self.server.etag = '"v2"'
        orig(self)

    Handler.do_GET = do_GET
    try:
        fetch(server.url)
    finally:
        Handler.do_GET = orig
    res.refresh_from_db()
    assert res.state == Resource.STATE_FINISHED
    assert res.status_code == 502
    assert res.downloaded_bytes < len(DATA)


def test_fetch_segmented_wrong_content_range(db, segmented, server):
    res = Resource.objects.create(url=server.url)
    orig = Handler.do_GET

    def do_GET(self):
        # Good probe, then ranges that do not start where they were asked
        self.server.shift = 1 if len(self.server.requests) >= 2 else 0
        orig(self)

    Handler.do_GET = do_GET
    try:
        fetch(server.url)
    finally:
        Handler.do_GET = orig
    res.refresh_from_db()
    assert res.status_code == 502


def test_stream_while_segmented(transactional_db, segmented, server):
    # A client streaming the resource during a segmented download gets the
    # bytes in order, never the holes still being filled
    server.delay = 0.3
    res = Resource.objects.create(url=server.url)
    t = threading.Thread(target=fetch, args=(server.url,))
    t.start()
    deadline = time.monotonic() + 10
    while res.state == Resource.STATE_SCHEDULED and time.monotonic() < deadline:
        time.sleep(0.01)
        res.refresh_from_db()
    assert res.state == Resource.STATE_DOWNLOADING
    assert res.downloaded_bytes is not None
    chunks = list(res.stream())
    t.join()
    assert len(chunks) > 1
    assert (
        hashlib.sha256(b"".join(chunks)).hexdigest() == hashlib.sha256(DATA).hexdigest()
    )


def test_fetch_resume(db, segmented, server):
    segmented.DOWNLOAD_CONCURRENCY = 1
    server.drop_full = True
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 200
    assert res.downloaded_bytes is None
    assert digest(res) == hashlib.sha256(DATA).hexdigest()
    assert len(server.requests) == 2
    rng, ifr = server.requests[1]
    assert re.fullmatch(r"bytes=\d+-", rng)
    assert ifr == ETAG


def test_fetch_resume_changed(db, segmented, server):
    # The remote changed before the resume: If-Range gets a full 200 back
    segmented.DOWNLOAD_CONCURRENCY = 1
    server.drop_full = True
    server.changed = True
    server.etag = '"v2"'
    orig = Handler.do_GET

    def do_GET(self):
        orig(self)
        self.server.etag = '"v3"'

    Handler.do_GET = do_GET
    try:
        res = Resource.objects.create(url=server.url)
        fetch(server.url)
    finally:
        Handler.do_GET = orig
    res.refresh_from_db()
    assert res.status_code == 502


def test_fetch_resume_wrong_content_range(db, segmented, server):
    segmented.DOWNLOAD_CONCURRENCY = 1
    server.drop_full = True
    server.shift = 1
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 502


def reply(handler, status, body=b"", headers=None):
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write(body)


def fail_ranges(status, times):
    """Answer the first `times` ranges after the probe with `status`"""
    left = [times]

    def hook(handler, rng):
        if rng and rng != "bytes=0-0" and left[0] > 0:
            left[0] -= 1
            reply(handler, status, headers={"Retry-After": "0"})
            return True
        return False

    return hook


@pytest.mark.parametrize("status", [429, 500, 503])
def test_fetch_segmented_transient_error(db, segmented, server, status):
    # urllib3 retries the status codes in the forcelist
    segmented.DOWNLOAD_RETRY = 3
    server.hook = fail_ranges(status, 2)
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 200
    assert digest(res) == hashlib.sha256(DATA).hexdigest()


@pytest.mark.parametrize("status", [403, 404, 500, 503])
def test_fetch_segmented_persistent_error(db, segmented, server, status):
    # Ranges keep failing: the resource fails, with no partial file served
    segmented.DOWNLOAD_RETRY = 1
    segmented.RESOURCE_PARTIAL_DOWLOAD_RETRIES = 2
    server.hook = fail_ranges(status, 10**6)
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.state == Resource.STATE_FINISHED
    assert res.status_code in (502, 504)
    assert res.downloaded_bytes < len(DATA)
    # Each range request is only retried by urllib3, not again on top
    workers = segments_count(len(DATA))
    assert len(ranges(server)) - 1 <= workers * (segmented.DOWNLOAD_RETRY + 1)


def test_fetch_segmented_connection_refused(db, segmented, server, mocker):
    # The remote goes away after the first GET: fail without retrying ranges
    segmented.RESOURCE_PARTIAL_DOWLOAD_RETRIES = 5
    sleep = mocker.patch("kiss_cache.tasks.time.sleep")
    real_get = requests.Session.get

    def get(self, url, **kwargs):
        rng = kwargs.get("headers", {}).get("Range")
        if rng and rng != "bytes=0-0":
            raise requests.ConnectionError("refused")
        return real_get(self, url, **kwargs)

    mocker.patch.object(requests.Session, "get", get)
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.state == Resource.STATE_FINISHED
    assert res.status_code in (502, 504)
    assert not [c for c in sleep.call_args_list if c.args == (5,)]


@pytest.mark.parametrize("first", [True, False])
def test_fetch_segmented_stalled_range(db, segmented, server, first):
    # A range that sends its headers and then nothing hits the range read
    # timeout, well before the stall ends, and is requested again. The body of
    # the initial GET is not used, so a stall there does not matter.
    segmented.DOWNLOAD_TIMEOUT = 60
    segmented.DOWNLOAD_RANGE_READ_TIMEOUT = 0.5
    stalled = [False]

    def hook(handler, rng):
        # first: the initial GET sends its headers then stalls; otherwise the
        # first range request does
        if stalled[0] or rng == "bytes=0-0" or (rng is None) != first:
            return False
        stalled[0] = True
        begin, last = 0, len(DATA) - 1
        if rng:
            begin, last = (int(v) for v in rng[6:].split("-"))
            handler.send_response(206)
            handler.send_header("Content-Range", f"bytes {begin}-{last}/{len(DATA)}")
        else:
            handler.send_response(200)
        handler.send_header("Content-Length", str(last - begin + 1))
        handler.send_header("ETag", ETAG)
        handler.end_headers()
        handler.wfile.flush()
        time.sleep(12)
        return True

    server.hook = hook
    res = Resource.objects.create(url=server.url)
    start = time.monotonic()
    fetch(server.url)
    assert time.monotonic() - start < 10
    res.refresh_from_db()
    assert res.status_code == 200
    assert digest(res) == hashlib.sha256(DATA).hexdigest()


def test_fetch_segmented_disk_full(db, segmented, server, mocker):
    calls = [0]
    pwrite = os.pwrite

    def full(fd, data, offset):
        calls[0] += 1
        if calls[0] > 3:
            raise OSError(errno.ENOSPC, "No space left on device")
        return pwrite(fd, data, offset)

    mocker.patch("kiss_cache.tasks.os.pwrite", full)
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.state == Resource.STATE_FINISHED
    assert res.status_code == 504
    assert res.downloaded_bytes < len(DATA)


def test_fetch_segmented_redirect(db, segmented, server):
    # Every request is redirected, as with presigned S3 urls
    def hook(handler, rng):
        if handler.path == "/image.bin":
            reply(handler, 302, headers={"Location": "/real/image.bin"})
            return True
        return False

    server.hook = hook
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 200
    assert res.downloaded_bytes == len(DATA)
    assert digest(res) == hashlib.sha256(DATA).hexdigest()


def test_fetch_no_validator(db, segmented, server):
    # Without ETag or Last-Modified a change could not be detected
    server.etag = None
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 200
    assert res.downloaded_bytes is None
    assert ranges(server) == []
    assert digest(res) == hashlib.sha256(DATA).hexdigest()


def test_fetch_last_modified_validator(db, segmented, server):
    server.etag = None
    orig = Handler.end_headers

    def end_headers(self):
        self.send_header("Last-Modified", "Wed, 23 Dec 2026 10:00:00 GMT")
        orig(self)

    Handler.end_headers = end_headers
    try:
        res = Resource.objects.create(url=server.url)
        fetch(server.url)
    finally:
        Handler.end_headers = orig
    res.refresh_from_db()
    assert res.status_code == 200
    assert res.downloaded_bytes == len(DATA)
    assert server.requests[1] == ("bytes=0-0", "Wed, 23 Dec 2026 10:00:00 GMT")


def test_fetch_no_content_length(db, segmented, server):
    server.no_length = True
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 200
    assert res.downloaded_bytes is None
    assert ranges(server) == []
    assert res.content_length == len(DATA)


def test_fetch_encoded(db, segmented, server):
    # Range offsets apply to the encoded body: never segment it
    server.encoding = "br"
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.downloaded_bytes is None
    assert ranges(server) == []


def test_fetch_probe_wrong_total(db, segmented, server):
    # The probe claims another total length: keep a single stream
    def hook(handler, rng):
        if rng == "bytes=0-0":
            reply(
                handler,
                206,
                DATA[:1],
                {"ETag": ETAG, "Content-Range": f"bytes 0-0/{len(DATA) + 1}"},
            )
            return True
        return False

    server.hook = hook
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 200
    assert res.downloaded_bytes is None
    assert ranges(server) == ["bytes=0-0"]


@pytest.mark.parametrize("delta,segmented_expected", [(-1, False), (0, True)])
def test_fetch_threshold(db, segmented, server, delta, segmented_expected):
    segmented.DOWNLOAD_SEGMENTED_MIN_SIZE = len(DATA) - delta
    res = Resource.objects.create(url=server.url)
    fetch(server.url)
    res.refresh_from_db()
    assert res.status_code == 200
    assert (res.downloaded_bytes is not None) is segmented_expected
    assert digest(res) == hashlib.sha256(DATA).hexdigest()


def test_stream_client_disconnects(transactional_db, segmented, server):
    # A client going away mid-stream does not disturb the download
    server.delay = 0.2
    res = Resource.objects.create(url=server.url)
    t = threading.Thread(target=fetch, args=(server.url,))
    t.start()
    deadline = time.monotonic() + 10
    while res.downloaded_bytes in (None, 0) and time.monotonic() < deadline:
        time.sleep(0.01)
        res.refresh_from_db()
    it = res.stream()
    assert next(it)
    it.close()
    t.join()
    res.refresh_from_db()
    assert res.status_code == 200
    assert digest(res) == hashlib.sha256(DATA).hexdigest()
