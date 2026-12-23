# vim: set ts=4
#
# Copyright 2019 Linaro Limited
# Copyright 2024 NXP
#
# Author: Rémi Duraffort <remi.duraffort@linaro.org>
# Author: Andy Sabathier <andy.sabathier@nxp.com>
#
# SPDX-License-Identifier: MIT

import pytest
import time

from kiss_cache.models import FetchLog, Resource, Mirror


def test_resource_parse_ttl():
    assert Resource.parse_ttl("1d") == 60 * 60 * 24
    assert Resource.parse_ttl("18d") == 60 * 60 * 24 * 18
    assert Resource.parse_ttl("5h") == 60 * 60 * 5
    assert Resource.parse_ttl("34m") == 60 * 34
    assert Resource.parse_ttl("500s") == 500
    assert Resource.parse_ttl("42s") == 42

    with pytest.raises(NotImplementedError, match="Unknown TTL value"):
        Resource.parse_ttl("42t")
    with pytest.raises(Exception, match="The TTL should be positive"):
        Resource.parse_ttl("-1s")


def test_resource_path(db):
    res = Resource.objects.create(url="https://example.com/kernel")
    assert (
        res.path == "76/66828e5a43fe3e8c06c2e62ad216cc354c91da92f093d6d8a7c3dc9d1baa82"
    )


def test_resource_hash_headers():
    # No headers is the empty string, so unauthenticated resources keep their
    # original url-only path.
    assert Resource.hash_headers({}) == ""
    assert Resource.hash_headers(None) == ""

    # Header names are case-insensitive, values are not.
    assert Resource.hash_headers(
        {"Authorization": "Bearer x"}
    ) == Resource.hash_headers({"authorization": "Bearer x"})
    assert Resource.hash_headers(
        {"Authorization": "Bearer x"}
    ) != Resource.hash_headers({"Authorization": "Bearer y"})
    # A different header name is a different resource.
    assert Resource.hash_headers({"Authorization": "t"}) != Resource.hash_headers(
        {"Authentication": "t"}
    )


def test_resource_path_headers(db):
    # The same url fetched with different headers is stored in different files.
    plain = Resource.objects.create(url="https://example.com/kernel")
    auth = Resource.objects.create(
        url="https://example.com/kernel",
        headers_hash=Resource.hash_headers({"Authorization": "Bearer x"}),
    )
    other = Resource.objects.create(
        url="https://example.com/kernel",
        headers_hash=Resource.hash_headers({"Authorization": "Bearer y"}),
    )
    assert plain.path != auth.path
    assert auth.path != other.path
    # An empty headers_hash keeps the original url-only path.
    assert (
        plain.path
        == "76/66828e5a43fe3e8c06c2e62ad216cc354c91da92f093d6d8a7c3dc9d1baa82"
    )


def test_resource_total_size(db):
    assert Resource.total_size() == 0

    Resource.objects.create(url="http://example.com", content_length=4212)
    Resource.objects.create(url="http://example.org", content_length=5379)
    Resource.objects.create(url="http://example.net", content_length=2)
    assert Resource.total_size() == 4212 + 5379 + 2


def test_resource_is_over_quota(db, settings):
    settings.RESOURCE_QUOTA = 12
    assert Resource.is_over_quota() is False

    Resource.objects.create(url="http://example.com", content_length=4212)
    Resource.objects.create(url="http://example.org", content_length=5379)
    Resource.objects.create(url="http://example.net", content_length=2)
    assert Resource.is_over_quota() is True

    settings.RESOURCE_QUOTA = 4212 + 5379 + 2 - 1
    assert Resource.is_over_quota() is True

    settings.RESOURCE_QUOTA = 4212 + 5379 + 2 + 1
    assert Resource.is_over_quota() is False

    settings.RESOURCE_QUOTA = 0
    assert Resource.is_over_quota() is False


def test_resource_progress(db, settings, tmpdir):
    settings.DOWNLOAD_PATH = str(tmpdir)
    res = Resource.objects.create(url="https://example.com/kernel")
    assert res.progress() == "??"
    res.content_length = 56
    assert res.progress() == 0

    (tmpdir / "76").mkdir()
    (
        tmpdir / "76/66828e5a43fe3e8c06c2e62ad216cc354c91da92f093d6d8a7c3dc9d1baa82"
    ).write_text("hello", encoding="utf-8")
    assert res.progress() == 8


def test_resource_stream(db, monkeypatch, settings, tmpdir):
    monkeypatch.setattr(time, "sleep", lambda d: d)

    settings.DOWNLOAD_PATH = str(tmpdir)
    res = Resource.objects.create(url="https://example.com/kernel")
    (tmpdir / "76").mkdir()
    with (
        tmpdir / "76/66828e5a43fe3e8c06c2e62ad216cc354c91da92f093d6d8a7c3dc9d1baa82"
    ).open("wb") as f_out:
        f_out.write(b"hello")
        f_out.flush()
        it = res.stream()
        assert next(it) == b"hello"
        f_out.write(b" world")
        f_out.flush()
        assert next(it) == b" world"

        res.status_code = 200
        res.state = Resource.STATE_FINISHED
        res.save()
        f_out.write(b"!")
        f_out.flush()
        assert next(it) == b"!"
    with pytest.raises(StopIteration):
        next(it)


def test_resource_stream_errors(db, monkeypatch, settings, tmpdir):
    monkeypatch.setattr(time, "sleep", lambda d: d)

    settings.DOWNLOAD_PATH = str(tmpdir)
    res = Resource.objects.create(url="https://example.com/kernel", content_length=11)
    (tmpdir / "76").mkdir()
    with (
        tmpdir / "76/66828e5a43fe3e8c06c2e62ad216cc354c91da92f093d6d8a7c3dc9d1baa82"
    ).open("wb") as f_out:
        f_out.write(b"hello")
        f_out.flush()
        it = res.stream()
        assert next(it) == b"hello"
        f_out.write(b" world")
        f_out.flush()
        assert next(it) == b" world"

        res.status_code = 403
        res.state = Resource.STATE_FINISHED
        res.save()
    # The length is right: no exception will be raised
    with pytest.raises(StopIteration):
        next(it)


def test_resource_stream_errors_2(db, monkeypatch, settings, tmpdir):
    monkeypatch.setattr(time, "sleep", lambda d: d)

    settings.DOWNLOAD_PATH = str(tmpdir)
    res = Resource.objects.create(url="https://example.com/kernel", content_length=13)
    (tmpdir / "76").mkdir()
    with (
        tmpdir / "76/66828e5a43fe3e8c06c2e62ad216cc354c91da92f093d6d8a7c3dc9d1baa82"
    ).open("wb") as f_out:
        f_out.write(b"hello")
        f_out.flush()
        it = res.stream()
        assert next(it) == b"hello"
        f_out.write(b" world")
        f_out.flush()
        assert next(it) == b" world"

        res.status_code = 403
        res.state = Resource.STATE_FINISHED
        res.save()
    # The length is wrong: an exception should be raised
    with pytest.raises(Exception, match="Resource length streamed is wrong: 11 vs 13"):
        next(it)


def test_resource_stream_errors_3(db, monkeypatch, settings, tmpdir):
    monkeypatch.setattr(time, "sleep", lambda d: d)

    settings.DOWNLOAD_PATH = str(tmpdir)
    res = Resource.objects.create(url="https://example.com/kernel")
    (tmpdir / "76").mkdir()
    with (
        tmpdir / "76/66828e5a43fe3e8c06c2e62ad216cc354c91da92f093d6d8a7c3dc9d1baa82"
    ).open("wb") as f_out:
        f_out.write(b"hello")
        f_out.flush()
        it = res.stream()
        assert next(it) == b"hello"
        f_out.write(b" world")
        f_out.flush()
        assert next(it) == b" world"

        res.delete()
    # the length is unknown: an exception should be raised
    with pytest.raises(Exception, match="Resource was deleted and length is unknown"):
        next(it)


def test_resource_stream_errors_4(db, monkeypatch, settings, tmpdir):
    monkeypatch.setattr(time, "sleep", lambda d: d)

    settings.DOWNLOAD_PATH = str(tmpdir)
    res = Resource.objects.create(url="https://example.com/kernel", content_length=13)
    (tmpdir / "76").mkdir()
    with (
        tmpdir / "76/66828e5a43fe3e8c06c2e62ad216cc354c91da92f093d6d8a7c3dc9d1baa82"
    ).open("wb") as f_out:
        f_out.write(b"hello")
        f_out.flush()
        it = res.stream()
        assert next(it) == b"hello"
        f_out.write(b" world")
        f_out.flush()
        assert next(it) == b" world"

        res.delete()
    # the length is unknown: an exception should be raised
    with pytest.raises(
        Exception, match="Resource was deleted and streamed length is wrong: 11 vs 13"
    ):
        next(it)


def test_resource_stream_errors_5(db, monkeypatch, settings, tmpdir):
    monkeypatch.setattr(time, "sleep", lambda d: d)

    settings.DOWNLOAD_PATH = str(tmpdir)
    res = Resource.objects.create(url="https://example.com/kernel", content_length=11)
    (tmpdir / "76").mkdir()
    with (
        tmpdir / "76/66828e5a43fe3e8c06c2e62ad216cc354c91da92f093d6d8a7c3dc9d1baa82"
    ).open("wb") as f_out:
        f_out.write(b"hello")
        f_out.flush()
        it = res.stream()
        assert next(it) == b"hello"
        f_out.write(b" world")
        f_out.flush()
        assert next(it) == b" world"

        res.delete()
    # the length is good: no exception should be raised
    with pytest.raises(StopIteration):
        next(it)


@pytest.mark.django_db
def test_create_mirror():
    mirror = Mirror.objects.create(
        url_pattern=r"http(s)?:\/\/mirror.*.com\/.*",
        mirrors="mirror1.com\nmirror2.com\nmirror3.com",
    )

    assert mirror.url_pattern == r"http(s)?:\/\/mirror.*.com\/.*"
    assert mirror.mirrors == "mirror1.com\nmirror2.com\nmirror3.com"

    assert str(mirror) == r"Mirrors for pattern: http(s)?:\/\/mirror.*.com\/.*"


@pytest.mark.django_db
def test_get_preferred_mirrors():
    # Créer une instance de Mirror
    mirror = Mirror.objects.create(
        url_pattern=r"http(s)?:\/\/mirror.*.com\/.*",
        mirrors="mirror1.com\nmirror2.com\nmirror3.com",
    )

    # Vérifier que la méthode get_preferred_mirrors retourne la bonne liste
    preferred_mirrors = mirror.get_preferred_mirrors()
    assert preferred_mirrors == ["mirror1.com", "mirror2.com", "mirror3.com"]


@pytest.mark.django_db
def test_match_url_valid():
    mirror = Mirror.objects.create(
        url_pattern=r"https:\/\/mirror.*.com\/.*",
        mirrors="mirror1.com\nmirror2.com\nmirror3.com",
    )

    assert mirror.match_url("https://mirror3.com/")
    assert mirror.match_url("https://mirror1.com/")


@pytest.mark.django_db
def test_match_url_invalid_pattern():
    mirror = Mirror.objects.create(
        url_pattern=r"https:\/\/mirror.*.com\/.*",
        mirrors="mirror1.com\nmirror2.com\nmirror3.com",
    )

    assert not mirror.match_url("http://example.com/")
    assert not mirror.match_url("ftp://mirror1.org/")


@pytest.mark.django_db
def test_mirror_creation_without_pattern():
    mirror = Mirror.objects.create(
        url_pattern=r"https:\/\/mirror.*.com\/.*", mirrors=""
    )

    assert mirror.mirrors == ""


def test_fetchlog_origin_of():
    assert FetchLog.origin_of("https://example.com") == "example.com"
    assert FetchLog.origin_of("https://example.com/file.img") == "example.com"
    assert (
        FetchLog.origin_of("https://example.com:8443/artifacts/a/b.img?token=x")
        == "example.com/artifacts"
    )
    assert FetchLog.origin_of("not a url") == ""


def test_fetchlog_speed():
    assert FetchLog(size=10 * 1024 * 1024, duration=2).speed == 5.0
    assert FetchLog(size=10, duration=0).speed == 0.0


def test_resource_stream_watermark(db, monkeypatch, settings, tmpdir):
    monkeypatch.setattr(time, "sleep", lambda d: d)

    # A segmented download writes out of order: only the contiguous prefix,
    # downloaded_bytes, is streamed
    settings.DOWNLOAD_PATH = str(tmpdir)
    res = Resource.objects.create(
        url="https://example.com/kernel",
        content_length=11,
        downloaded_bytes=0,
        state=Resource.STATE_DOWNLOADING,
    )
    (tmpdir / "76").mkdir()
    with (
        tmpdir / "76/66828e5a43fe3e8c06c2e62ad216cc354c91da92f093d6d8a7c3dc9d1baa82"
    ).open("wb") as f_out:
        f_out.write(b"hel")
        f_out.seek(6)
        f_out.write(b"world")
        f_out.flush()
        Resource.objects.filter(pk=res.pk).update(downloaded_bytes=3)
        res.refresh_from_db()
        it = res.stream()
        assert next(it) == b"hel"

        f_out.seek(3)
        f_out.write(b"lo ")
        f_out.flush()
        Resource.objects.filter(pk=res.pk).update(
            downloaded_bytes=11, state=Resource.STATE_FINISHED, status_code=200
        )
        assert next(it) == b"lo world"
    with pytest.raises(StopIteration):
        next(it)
    assert res.progress() == 100
