from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from catalog.models import ViewingPlan, ViewingPriority
from catalog.viewing import parse_viewing_priority

from .mixed_catalog import render_saved_catalog


@login_required(login_url="client_login")
@require_http_methods(["GET", "HEAD", "POST"])
def watchlist(request):
    plans = ViewingPlan.objects.filter(user=request.user)
    if request.method == "POST":
        plan_id = request.POST.get("plan_id", "")
        priority = parse_viewing_priority(request.POST.get("priority"))
        if not (plan_id.isascii() and plan_id.isdecimal() and len(plan_id) < 19) or priority is None:
            return HttpResponseBadRequest()
        if not plans.filter(pk=int(plan_id)).update(priority=priority):
            raise Http404
        return redirect(reverse("client_watchlist", query=request.GET))
    selected_priorities = {
        priority for value in request.GET.getlist("priority")
        if (priority := parse_viewing_priority(value)) is not None
    }
    if selected_priorities:
        plans = plans.filter(priority__in=selected_priorities)
    return render_saved_catalog(
        request, plans.order_by("pk"),
        section="client_watchlist", title=_("Посмотреть"), is_watchlist=True,
        extra_fields=("pk", "priority"), priority_choices=ViewingPriority.choices,
        selected_priorities=selected_priorities,
    )
