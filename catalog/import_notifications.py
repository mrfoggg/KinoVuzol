import time
from datetime import datetime, timedelta
from math import ceil
from zoneinfo import ZoneInfo

from celery import states
from celery.result import result_from_tuple
from django.http import JsonResponse
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from redis.exceptions import RedisError

from integrations.jellyfin_import import JellyfinAuthorizationError
from kinovuzol.celery import app


SESSION_KEY = "catalog_pending_imports"
CALENDAR_IDLE_TIMEOUT = timedelta(minutes=15).total_seconds()


def calendar_refresh_label(deadline):
    local_time = datetime.fromtimestamp(ceil(deadline), ZoneInfo("Europe/Kyiv"))
    return _("Ручное обновление станет доступно к %(time)s") % {"time": local_time.strftime("%H:%M:%S")}


def parent_task_ids(result):
    parent = result.parent
    while parent is not None:
        yield parent.id
        parent = parent.parent


def track_import(
    request, result, provider, title, *, bulk=False, staged=False, refresh_path="", allow_partial=False,
    calendar=False,
):
    pending = request.session.get(SESSION_KEY, {})
    pending[result.id] = {
        "provider": str(provider), "title": str(title), "queued_at": time.time(),
        "parent_ids": list(parent_task_ids(result)), "bulk": bulk, "staged": staged, "refresh_path": refresh_path,
        "allow_partial": allow_partial,
        "calendar": calendar,
    }
    request.session[SESSION_KEY] = pending


def is_full_detail_get(request):
    return request.method == "GET" and not any(
        request.headers.get(header) == "1" for header in ("X-Media-Detail-Fragment", "X-Catalog-Fragment")
    )


def page_refresh_pending(request, *, path=None):
    path = request.path if path is None else path
    return any(
        item.get("refresh_path") == path
        for item in request.session.get(SESSION_KEY, {}).values()
    )


def chain_status(result, parent_ids):
    status = result.state
    # Если первый шаг упал, у последнего шага может не быть результата.
    # If the first step fails, the last step may have no result.
    if status not in states.READY_STATES:
        for parent_id in parent_ids:
            parent_status = app.AsyncResult(parent_id).state
            if parent_status in {states.FAILURE, states.REVOKED}:
                return parent_status
    return status


def bulk_task_statuses(batch):
    for saved_result in batch["imports"]:
        child = result_from_tuple(saved_result, app=app)
        yield child, chain_status(child, parent_task_ids(child))


def expire_idle_calendar_tasks(task_statuses, started_at, now):
    unfinished = sum(status not in states.READY_STATES for _, status in task_statuses)
    if not unfinished:
        return task_statuses, 0, None
    # Отсчитываем ожидание от последнего готового результата, чтобы не прерывать длинную очередь.
    # Measure the idle time from the last completed result so a long queue can keep progressing.
    latest = max(
        (child.date_done.timestamp() for child, status in task_statuses
         if status in states.READY_STATES and child.date_done),
        default=started_at,
    )
    deadline = max(started_at, latest) + CALENDAR_IDLE_TIMEOUT
    if now < deadline:
        return task_statuses, 0, deadline
    return [
        (child, status if status in states.READY_STATES else states.FAILURE)
        for child, status in task_statuses
    ], unfinished, None


def bulk_status(batch, task_statuses, *, allow_partial=False):
    failed = batch["dispatch_failed"]
    unfinished = False
    warnings = batch.get("warnings", 0)
    for child, status in task_statuses:
        if status not in states.READY_STATES:
            unfinished = True
        elif status != states.SUCCESS:
            if allow_partial:
                warnings += 1
            else:
                failed = True
        elif allow_partial and isinstance(child.result, dict):
            warnings += child.result.get("warnings", 0)
    if unfinished:
        return states.STARTED, 0
    return (states.FAILURE if failed else states.SUCCESS), warnings


def update_stages(batch, task_statuses):
    grouped = {}
    for child, status in task_statuses:
        label = batch.get("stages", {}).get(child.id)
        if label:
            grouped.setdefault(label, []).append(status)
    stages = []
    for label, statuses in grouped.items():
        if any(status in {states.FAILURE, states.REVOKED} for status in statuses):
            message = _("Ошибка")
        elif all(status == states.SUCCESS for status in statuses):
            message = _("Завершено")
        elif label == "IMDb" and all(
            status in states.READY_STATES for key, values in grouped.items() if key != label for status in values
        ):
            message = _("Обновляются рейтинги IMDb")
        else:
            message = _("В ожидании или в процессе")
        stages.append({
            "label": "TheTVDB" if label == "tvdb" else label.upper() if label == "tmdb" else label,
            "message": message,
            "notify": label == "IMDb" and message == _("Обновляются рейтинги IMDb")
            or any(status in {states.FAILURE, states.REVOKED} for status in statuses)
            or all(status == states.SUCCESS for status in statuses),
        })
    if batch["dispatch_failed"]:
        stages.append({"label": "", "message": _("Часть задач не удалось поставить в очередь.")})
    return stages


def is_client_import(item):
    return bool(item.get("staged") or item.get("refresh_path"))


@require_POST
def import_notifications(request):
    pending = request.session.get(SESSION_KEY, {})
    notifications = []
    progress = []
    queued = []
    calendar_refresh_labels = {}
    client = request.headers.get("X-Import-Progress") == "1"
    remaining = {}
    expires = app.conf.result_expires
    if isinstance(expires, timedelta):
        expires = expires.total_seconds()
    now = time.time()
    cutoff = now - expires if expires else None
    for task_id, item in pending.items():
        if client != is_client_import(item):
            remaining[task_id] = item
            continue
        is_page_refresh = client and item.get("refresh_path")
        if is_page_refresh and not item.get("queued_notified"):
            # Показываем постановку даже для задач, завершившихся до первого опроса.
            # Show the queue confirmation even when the task finishes before the first poll.
            queued.append({
                "id": task_id, "title": item["title"],
                "message": _("Обновление поставлено в очередь."),
            })
            item = {**item, "queued_notified": True}
        warnings = 0
        updated = 0
        releases_changed = False
        timed_out = 0
        stages = []
        waiting_for_tasks = False
        deadline = item["queued_at"] + CALENDAR_IDLE_TIMEOUT if item.get("calendar") else None
        try:
            result = app.AsyncResult(task_id)
            status = chain_status(result, item.get("parent_ids", []))
            if deadline is not None and status not in states.READY_STATES and now >= deadline:
                status = states.FAILURE
                timed_out = 1
            # Берём тип ошибки из результата задачи. Текст журнала в админку не передаём.
            jellyfin_auth_failed = status == states.FAILURE and isinstance(
                result.result, JellyfinAuthorizationError,
            )
            if status == states.SUCCESS and item.get("bulk"):
                batch = result.result
                task_statuses = list(bulk_task_statuses(batch))
                if item.get("calendar"):
                    dispatched_at = result.date_done.timestamp() if result.date_done else item["queued_at"]
                    task_statuses, timed_out, deadline = expire_idle_calendar_tasks(task_statuses, dispatched_at, now)
                status, warnings = bulk_status(
                    batch, task_statuses, allow_partial=item.get("allow_partial") or item["provider"] == "Jellyfin",
                )
                waiting_for_tasks = status not in states.READY_STATES
                if item.get("calendar") and not waiting_for_tasks:
                    results = [
                        child.result
                        for child, child_status in task_statuses
                        if child_status == states.SUCCESS and isinstance(child.result, dict)
                    ]
                    updated = sum(data.get("updated", 0) for data in results)
                    releases_changed = any(data.get("release_changed", data.get("updated", 0)) for data in results)
                    warnings += int(batch["dispatch_failed"])
                    if warnings and not updated:
                        status = states.FAILURE
                if item.get("staged"):
                    stages = update_stages(batch, task_statuses)
        except RedisError:
            # При перезапуске Redis оставляем уведомление до следующей проверки.
            # If Redis restarts, keep the notification pending until the next check.
            remaining[task_id] = item
            continue
        if item.get("calendar") and status in states.READY_STATES:
            if item["provider"] == "TVmaze":
                if timed_out:
                    message = _("Время ожидания проверки через TVmaze истекло. Задач без результата: %(timed_out)s.")
                elif warnings or status != states.SUCCESS:
                    message = _("Проверка времени эфира через TVmaze завершилась с ошибками.")
                elif releases_changed:
                    message = _("Время эфира обновлено по данным TVmaze.")
                else:
                    message = _("TVmaze проверен. Изменений во времени эфира нет.")
            elif timed_out:
                message = _("Ожидание обновления календаря истекло. Обновлено карточек провайдеров: %(updated)s. Задач без результата: %(timed_out)s.")
            elif status != states.SUCCESS and not updated:
                message = _("Не удалось обновить календарь. Подробности в журнале Celery.")
            elif warnings:
                message = _("Календарь обновлён с предупреждениями. Обновлено карточек провайдеров: %(updated)s. Предупреждений: %(count)s.")
            elif releases_changed:
                message = _("Календарь обновлён. Обновлено карточек провайдеров: %(updated)s.")
            else:
                message = _("Календарь проверен. Изменений в расписании релизов нет.")
        elif status == states.SUCCESS and warnings:
            message = _("Импорт завершён с предупреждениями: %(provider)s — %(title)s. Предупреждений: %(count)s. Подробности в журнале Celery.")
        elif status == states.SUCCESS:
            message = _("Импорт завершён: %(provider)s — %(title)s.")
        elif jellyfin_auth_failed:
            message = _("Jellyfin отклонил API-ключ. Проверьте его в настройках.")
        elif status == states.FAILURE:
            message = _("Импорт завершён с ошибками: %(provider)s — %(title)s. Подробности в журнале Celery.")
        elif status == states.REVOKED:
            message = _("Импорт не завершён: %(provider)s — %(title)s. Подробности в журнале Celery.")
        elif not waiting_for_tasks and status == states.PENDING and cutoff is not None and item["queued_at"] < cutoff:
            message = _("Статус импорта недоступен: %(provider)s — %(title)s.")
        else:
            remaining[task_id] = item
            if deadline is not None and is_page_refresh:
                calendar_refresh_labels[is_page_refresh] = calendar_refresh_label(deadline)
            if item.get("staged"):
                progress.append({
                    "id": task_id, "title": item["title"], "stages": stages,
                    "message": "" if is_page_refresh else (
                        _("Обновление в процессе.") if stages else _("Обновление поставлено в очередь.")
                    ),
                })
            continue
        notifications.append({
            "id": task_id, "title": item["title"], "stages": stages,
            "success": status == states.SUCCESS or (bool(item.get("calendar")) and updated > 0),
            "warning": warnings > 0 and (status == states.SUCCESS or (bool(item.get("calendar")) and updated > 0)),
            "message": message % {**item, "count": warnings, "updated": updated, "timed_out": timed_out},
        })

    if queued or notifications:
        request.session[SESSION_KEY] = remaining
    if client:
        return JsonResponse({"queued": queued, "progress": progress, "notifications": notifications,
                             "calendar_refresh_labels": calendar_refresh_labels,
                             "refresh_paths": [item["refresh_path"] for item in remaining.values() if item.get("refresh_path")],
                             "keep_polling": any(is_client_import(item) for item in remaining.values())})
    return render(request, "admin/import_notifications.html", {

        "keep_polling": any(not is_client_import(item) for item in remaining.values()),
        "notifications": notifications,
    })
