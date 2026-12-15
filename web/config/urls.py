"""config URL Configuration.

Milestones 1-4 wired only the Django admin; Milestone 5 adds the office
staff web interface (accounts, dashboard, storage, reports, catalog pages)
implemented in the ``office`` app (all logic inside view functions).
"""
from django.contrib import admin
from django.contrib.auth.views import redirect_to_login
from django.urls import include, path, reverse


def admin_login(request, extra_context=None):
    """Send /admin/login/ to the office login, which carries the brute-force
    guard, so the admin has no second, unthrottled password form."""
    return redirect_to_login(
        request.GET.get("next") or reverse("admin:index"),
        login_url=reverse("login_page"),
    )


admin.site.login = admin_login

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("office.urls")),
]
