# -*- coding: utf-8 -*-
# vim: set ts=4
#
# Copyright 2019 Linaro Limited
#
# Author: Rémi Duraffort <remi.duraffort@linaro.org>
#
# SPDX-License-Identifier: MIT

from collections import defaultdict
import contextlib
from datetime import timedelta
import pathlib
import statistics as stats
import time

from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db import IntegrityError
from django.db.models import F
from django.db.models.functions import Now
from django.conf import settings
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_safe

from kiss_cache.__about__ import __version__
from kiss_cache.models import FetchLog, Resource, Statistic
from kiss_cache.tasks import fetch
from kiss_cache.utils import (
    check_client_ip,
    is_client_allowed,
    get_user_ip,
    get_mirror_url,
)


def index(request):
    return render(
        request,
        "kiss_cache/index.html",
        {
            "api_url": request.build_absolute_uri(reverse("api.fetch")),
            "delete_url": request.build_absolute_uri(reverse("api.delete")),
            "version": __version__,
        },
    )


def help(request):
    return render(
        request,
        "kiss_cache/help.html",
        {
            "ALLOWED_NETWORKS": settings.ALLOWED_NETWORKS,
            "user_ip": get_user_ip(request),
            "user_ip_allowed": is_client_allowed(request),
            "api_url": request.build_absolute_uri(reverse("api.fetch")),
            "delete_url": request.build_absolute_uri(reverse("api.delete")),
            "XSENDFILE_BACKEND": settings.XSENDFILE_BACKEND,
        },
    )


def statistics(request):
    # Compute the quota and current size
    size = Resource.total_size()
    quota = settings.RESOURCE_QUOTA
    progress = 0
    with contextlib.suppress(Exception):
        progress = round(size / quota * 100)
    if progress >= 85:
        progress_status = "danger"
    elif progress >= 60:
        progress_status = "warning"
    else:
        progress_status = "success"

    # Count the resources
    query = Resource.objects.all()
    scheduled = query.filter(state=Resource.STATE_SCHEDULED).count()
    downloading = query.filter(state=Resource.STATE_DOWNLOADING).count()
    successes = query.filter(state=Resource.STATE_FINISHED, status_code=200).count()
    failures = (
        query.filter(state=Resource.STATE_FINISHED).exclude(status_code=200).count()
    )

    # Compute average usage
    average_usage = "??"
    with contextlib.suppress(ZeroDivisionError):
        average_usage = round(Resource.total_usage() / (successes + failures))

    return render(
        request,
        "kiss_cache/statistics.html",
        {
            "total_size": size,
            "average_usage": average_usage,
            "quota": quota,
            "progress": progress,
            "progress_status": progress_status,
            "scheduled_count": scheduled,
            "downloading_count": downloading,
            "successes_count": successes,
            "successes_total_count": Statistic.successes(),
            "failures_count": failures,
            "failures_total_count": Statistic.failures(),
            "statistics_download": Statistic.download(),
            "statistics_upload": Statistic.upload(),
            "statistics_requests": Statistic.requests(),
        },
    )


def summarize(speeds):
    """Count and p10/median/p90 of a list of speeds"""
    if not speeds:
        return {"count": 0, "p10": None, "median": None, "p90": None}
    if len(speeds) == 1:
        p10 = p90 = speeds[0]
    else:
        deciles = stats.quantiles(speeds, n=10, method="inclusive")
        p10, p90 = deciles[0], deciles[-1]
    return {
        "count": len(speeds),
        "p10": round(p10, 2),
        "median": round(stats.median(speeds), 2),
        "p90": round(p90, 2),
    }


def speed_stats(days):
    """Origin download speeds (MiB/s) over the last days, per origin"""
    since = timezone.now() - timedelta(days=days)
    origins = {}
    for entry in FetchLog.objects.filter(started_at__gte=since).order_by("started_at"):
        data = origins.setdefault(
            entry.origin,
            {
                "fetches": 0,
                "failures": 0,
                "bytes": 0,
                "speeds": [],
                "by_day": defaultdict(list),
                "by_hour": defaultdict(list),
            },
        )
        data["fetches"] += 1
        if entry.status_code != 200:
            data["failures"] += 1
            continue
        data["bytes"] += entry.size
        if entry.size < settings.FETCH_STATS_MIN_SIZE or entry.duration <= 0:
            continue
        speed = entry.speed
        data["speeds"].append(speed)
        data["by_day"][entry.started_at.date().isoformat()].append(speed)
        data["by_hour"][entry.started_at.hour].append(speed)

    return {
        "days": days,
        "since": since,
        "min_size": settings.FETCH_STATS_MIN_SIZE,
        "unit": "MiB/s",
        "origins": {
            origin: {
                "fetches": data["fetches"],
                "failures": data["failures"],
                "bytes": data["bytes"],
                **summarize(data["speeds"]),
                "by_day": {k: summarize(v) for k, v in sorted(data["by_day"].items())},
                "by_hour": {
                    k: summarize(v) for k, v in sorted(data["by_hour"].items())
                },
            }
            for origin, data in sorted(origins.items())
        },
    }


def stats_days(request):
    try:
        days = int(request.GET.get("days", 14))
    except ValueError:
        days = 14
    return min(max(days, 1), settings.FETCH_LOG_RETENTION_DAYS)


def speeds(request):
    data = speed_stats(stats_days(request))
    # Scale the bars on the fastest p90
    top = max(
        [o["p90"] for o in data["origins"].values() if o["p90"] is not None] or [1]
    )
    for origin in data["origins"].values():
        for group in ("by_day", "by_hour"):
            for summary in origin[group].values():
                summary["width"] = round((summary["median"] or 0) / top * 100)
    return render(
        request,
        "kiss_cache/speeds.html",
        {"data": data, "days_choices": [1, 7, 14, 30, 90]},
    )


def resources(request, page=1, state="successes"):
    # Default order
    default_order = "url" if state in ["scheduled", "downloading"] else "-last_usage"

    # Sort order
    order = request.GET.get("order", default_order)
    attribute = order[1:] if order[0] == "-" else order
    if not hasattr(Resource, attribute):
        return HttpResponseBadRequest(f"Invalid sort order '{order}'")

    # Build the query
    query = Resource.objects.order_by(order, "-last_usage")
    scheduled = query.filter(state=Resource.STATE_SCHEDULED).count()
    downloading = query.filter(state=Resource.STATE_DOWNLOADING).count()
    successes = query.filter(state=Resource.STATE_FINISHED, status_code=200).count()
    failures = (
        query.filter(state=Resource.STATE_FINISHED).exclude(status_code=200).count()
    )

    if state == "scheduled":
        query = query.filter(state=Resource.STATE_SCHEDULED)
    elif state == "downloading":
        query = query.filter(state=Resource.STATE_DOWNLOADING)
    elif state == "successes":
        query = query.filter(state=Resource.STATE_FINISHED, status_code=200)
    elif state == "failures":
        query = query.filter(state=Resource.STATE_FINISHED).exclude(status_code=200)
    else:
        return HttpResponseBadRequest("Invalid state")

    paginator = Paginator(query, 25)
    try:
        page = paginator.page(page)
    except PageNotAnInteger:
        return HttpResponseBadRequest()
    except EmptyPage:
        raise Http404()

    return render(
        request,
        "kiss_cache/resources.html",
        {
            "resources": page,
            "order": order,
            "order_reversed": order[0] == "-",
            "default_order": default_order,
            "state": state,
            "url_name": "resources." + state,
            "scheduled_count": scheduled,
            "downloading_count": downloading,
            "successes_count": successes,
            "failures_count": failures,
        },
    )


class HttpResponseServieUnavailable(HttpResponse):
    status_code = 503


@require_safe
def api_health(request):
    if pathlib.Path(settings.SHUTDOWN_PATH).exists():
        return HttpResponseServieUnavailable("Graceful shutdown")
    return HttpResponse("ok")


@check_client_ip
@require_safe
def api_delete(request):
    url = request.GET.get("url")
    if url is None:
        return HttpResponseBadRequest("'url' should be specified")

    # A url can now be cached several times with different headers. Deleting by
    # url removes every cached copy of it.
    resources = Resource.objects.filter(url=url)
    if not resources.exists():
        raise Http404()

    # Delete one by one so the post_delete signal unlinks each file.
    for res in resources:
        res.delete()
    return HttpResponse("Resource deleted")


@check_client_ip
@require_safe
def api_fetch(request, filename=None):
    url = request.GET.get("url")
    ttl = request.GET.get("ttl", settings.DEFAULT_TTL)
    passheaders = request.GET.get("passheaders", settings.PASS_HEADERS)
    passheaders = passheaders.split(",") if passheaders else []
    reqheaders = dict(request.headers)
    extra_headers = {}

    for pheader in passheaders:
        for rheader in reqheaders:
            if rheader.casefold() == pheader.casefold():
                extra_headers.update({rheader: reqheaders[rheader]})

    mirror_url = get_mirror_url(url)
    if mirror_url:
        url = mirror_url

    if url and filename is None:
        # Take last part of url provided as parameter for Content-Disposition header
        filename = url.split("/")[-1]

    # Check parameters
    if url is None:
        return HttpResponseBadRequest("'url' should be specified")
    # Parse the TTL
    try:
        ttl = Resource.parse_ttl(ttl)
    except Exception:
        return HttpResponseBadRequest("Invalid 'ttl' value")

    # A resource is unique by url and headers: a client fetching with different
    # credentials gets its own resource, downloaded with its own headers. This
    # is what lets several clients share (or not) a url with their own tokens,
    # while the remote decides who may fetch it.
    headers_hash = Resource.hash_headers(extra_headers)
    try:
        # TODO: remove in case of exception in this function
        res, created = Resource.objects.get_or_create(
            url=url, headers_hash=headers_hash
        )
    except IntegrityError:
        res = Resource.objects.get(url=url, headers_hash=headers_hash)
        created = False

    # Set the last usage and increase the counter
    Resource.objects.filter(pk=res.pk).update(usage=F("usage") + 1, last_usage=Now())

    # If needed, fetch the url
    if created:
        # We don't know yet the size of the resource, so just check that the
        # quota is not already consumed
        if Resource.is_over_quota():
            Resource.objects.filter(pk=res.pk).update(
                state=Resource.STATE_FINISHED, status_code=507
            )
            return HttpResponse(status=507)

        # Set the ttl
        Resource.objects.filter(pk=res.pk).update(ttl=ttl)

        # Schedule the fetch task
        fetch.delay(res.url, extra_headers)
    else:
        # Set the TTL if the resulting date is earlier
        now = timezone.now()
        current_end = res.created_at + timedelta(seconds=res.ttl)
        new_end = now + timedelta(seconds=ttl)
        if current_end > new_end:
            ttl = (now - res.created_at).total_seconds() + ttl
            res.ttl = ttl
            Resource.objects.filter(pk=res.pk).update(ttl=ttl)

    # Wait for the task to start
    deadline = time.monotonic() + settings.FETCH_SCHEDULED_TIMEOUT
    res.refresh_from_db()
    while res.state == Resource.STATE_SCHEDULED:
        if time.monotonic() >= deadline:
            response = HttpResponseServieUnavailable("Download not started yet")
            response["Retry-After"] = "10"
            return response
        time.sleep(1)
        res.refresh_from_db()

    # Update the statistics (only for GET has with HEAD, django will just
    # return headers, not the body)
    if request.method == "GET":
        Statistic.requests(1)
        if res.content_length:
            Statistic.upload(res.content_length)

    # The task has been started.
    if res.state == Resource.STATE_DOWNLOADING:
        response = StreamingHttpResponse(res.stream())
        if res.content_length:
            response["Content-Length"] = res.content_length
        if res.content_type:
            response["Content-Type"] = res.content_type
        if filename:
            response["Content-Disposition"] = f"attachment; filename={filename}"
        return response
    elif res.state == Resource.STATE_FINISHED:
        # Check the status code
        if res.status_code != 200:
            return HttpResponse(status=res.status_code)

        # Use xsendfile or just return the file
        if settings.USE_XSENDFILE:
            response = HttpResponse()
            if settings.XSENDFILE_BACKEND == "apache2":
                response["X-Sendfile"] = res.fullpath.encode("utf-8")
            elif settings.XSENDFILE_BACKEND == "nginx":
                response["X-Accel-Redirect"] = ("/internal/" + res.path).encode("utf-8")
            else:
                raise NotImplementedError("Unknown xsendfile backend")
        else:
            response = FileResponse(res.open("rb"))

        if res.content_type:
            response["Content-Type"] = res.content_type
        if filename:
            response["Content-Disposition"] = f"attachment; filename={filename}"
        return response
    else:
        raise NotImplementedError("new state value?")


@require_safe
def api_status(request):
    disk_usage = Resource.total_size()
    disk_quota = settings.RESOURCE_QUOTA
    disk_usage_percent = round(disk_usage / disk_quota * 100)

    # Count the resources
    query = Resource.objects.all()
    scheduled = query.filter(state=Resource.STATE_SCHEDULED).count()
    downloading = query.filter(state=Resource.STATE_DOWNLOADING).count()
    successes = query.filter(state=Resource.STATE_FINISHED, status_code=200).count()
    failures = (
        query.filter(state=Resource.STATE_FINISHED).exclude(status_code=200).count()
    )

    return JsonResponse(
        {
            "timestamp": timezone.now(),
            "disk_usage": disk_usage,
            "disk_usage_percent": disk_usage_percent,
            "disk_quota": disk_quota,
            "instance": request.build_absolute_uri("/"),
            "resources_scheduled": scheduled,
            "resources_downloading": downloading,
            "resources_successes": successes,
            "resources_failures": failures,
            "resources_usage": Resource.total_usage(),
            "statistics_successes": Statistic.successes(),
            "statistics_failures": Statistic.failures(),
            "statistics_download": Statistic.download(),
            "statistics_upload": Statistic.upload(),
            "statistics_requests": Statistic.requests(),
            "version": __version__,
        }
    )


@require_safe
def api_stats_speeds(request):
    return JsonResponse(speed_stats(stats_days(request)))
