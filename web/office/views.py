"""Office staff web interface (Milestone 5).

All page logic lives directly inside view functions (no forms.py).
Pages are filled in one mini-milestone at a time; every page has a stub
upfront so the URL config resolves from day one.
"""
import csv
import json
import re
import urllib.request
import uuid
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.views import redirect_to_login
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.db.models.functions import TruncWeek
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import check_for_language, gettext as _
from django.views.static import serve as static_serve

from bot_app.models import TelegramUser
from bot_app.notifications import (
    notify_handover,
    notify_match_confirmed,
    notify_registered,
    notify_suggestion,
)
from catalog.models import Category, Color, Location
from matching.engine import score_breakdown, score_from_breakdown
from matching.models import Handover, MatchSuggestion
from matching.services import (
    OUTCOME_CONFIRMED,
    OUTCOME_ITEM_UNAVAILABLE,
    OUTCOME_NOOP,
    OUTCOME_REJECTED,
    OUTCOME_REPORT_CLOSED,
    OUTCOME_SOURCE_UNAVAILABLE,
    apply_decision,
)
from reports.models import FoundReport, LostReport
from storage.models import ItemStatusLog, StoredItem


# ---------------------------------------------------------------------------
# Access control for the whole office UI
# ---------------------------------------------------------------------------

def staff_required(view_func):
    """Gate behind BOTH login and staff status (all office pages).

    Anonymous visitors are sent to the login screen with a ``?next=``
    round-trip (validated by ``login_page`` — no open redirects);
    authenticated non-staff get a branded 403 instead of a redirect loop.
    Login, logout and language switching stay deliberately open.
    """
    @wraps(view_func)
    def _wrapped(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path(), login_url=reverse("login_page"))
        if not request.user.is_staff:
            raise PermissionDenied(_("You need office staff rights to open this page."))
        return view_func(request, *args, **kwargs)
    return _wrapped


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

# Brute-force guard for the login form (the Django admin login redirects here
# too, see config/urls.py). Failed attempts are counted in the shared cache
# per client IP and per IP+username; once a counter reaches its limit, every
# further attempt is refused for LOGIN_LOCKOUT_SECONDS without even checking
# the password.
LOGIN_MAX_FAILURES_PER_USER = 5
LOGIN_MAX_FAILURES_PER_IP = 20
LOGIN_LOCKOUT_SECONDS = 15 * 60


def _client_ip(request: HttpRequest) -> str:
    """The visitor's IP. Behind Caddy, REMOTE_ADDR is the proxy, so the last
    X-Forwarded-For hop (the one Caddy itself appended) is used; leading
    entries can be forged by the client and are ignored."""
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.META.get("REMOTE_ADDR", "")


def _login_rate_keys(request: HttpRequest, username: str) -> tuple[str, str]:
    ip = _client_ip(request)
    return f"login-fail:ip:{ip}", f"login-fail:user:{ip}:{username.lower()}"


def _login_locked(request: HttpRequest, username: str) -> bool:
    ip_key, user_key = _login_rate_keys(request, username)
    return (
        cache.get(ip_key, 0) >= LOGIN_MAX_FAILURES_PER_IP
        or cache.get(user_key, 0) >= LOGIN_MAX_FAILURES_PER_USER
    )


def _record_login_failure(request: HttpRequest, username: str) -> None:
    for key in _login_rate_keys(request, username):
        if not cache.add(key, 1, LOGIN_LOCKOUT_SECONDS):
            try:
                cache.incr(key)
            except ValueError:  # expired between add() and incr()
                cache.set(key, 1, LOGIN_LOCKOUT_SECONDS)


def login_page(request: HttpRequest) -> HttpResponse:
    """Office staff login — simple function view, no forms.py."""
    if request.user.is_authenticated:
        return redirect("dashboard")

    error = ""
    if request.method == "POST":
        username = (request.POST.get("username") or "").strip()
        password = request.POST.get("password") or ""
        if _login_locked(request, username):
            return render(
                request,
                "accounts/login.html",
                {"error": _("Too many failed login attempts. Try again in 15 minutes.")},
                status=429,
            )
        user = authenticate(request, username=username, password=password)
        if user is None:
            _record_login_failure(request, username)
        if user is not None:
            cache.delete(_login_rate_keys(request, username)[1])
            if not user.is_staff:
                error = _("This account is not allowed to use the office panel.")
            else:
                login(request, user)
                next_url = request.GET.get("next") or ""
                if next_url and not url_has_allowed_host_and_scheme(
                    next_url, allowed_hosts={request.get_host()},
                    require_https=request.is_secure(),
                ):
                    next_url = ""
                return redirect(next_url or reverse("dashboard"))
        else:
            error = _("Invalid username or password. Try again or contact the office administrator.")
    return render(request, "accounts/login.html", {"error": error})


def logout_view(request: HttpRequest) -> HttpResponse:
    """Log the staff member out and return to the login page."""
    if request.method == "POST":
        logout(request)
        return redirect("login_page")
    return redirect("login_page")


def switch_language(request: HttpRequest, code: str) -> HttpResponse:
    """Persist the chosen interface language (uz/ru/en) and come back."""
    if check_for_language(code):
        response = redirect(request.headers.get("referer") or reverse("dashboard"))
        request.session["office_language"] = code
        response.set_cookie("office_language", code, max_age=365 * 24 * 3600)
        return response
    return redirect("storage_item_list")


# ---------------------------------------------------------------------------
# Main dashboard (requirement 2 of the M5 web UI brief)
# ---------------------------------------------------------------------------

@staff_required
def dashboard_page(request: HttpRequest) -> HttpResponse:
    """Staff dashboard: five key metrics + two charts (Chart.js placeholders).

    All aggregation happens here (no forms.py); templates render only.
    Chart data reaches the page as JSON via the ``json_script`` filter.
    """
    lang = getattr(request, "LANGUAGE_CODE", "uz") or "uz"
    if lang not in ("uz", "ru", "en"):
        lang = "uz"

    today = timezone.localdate()

    # --- Metric cards -----------------------------------------------------
    active_items = StoredItem.objects.filter(status="in_storage")
    # "Expiring" = still valid today but not later than 7 days ahead;
    # overdue (already expired, awaiting disposal) must not slip in here.
    expiring = active_items.filter(
        retention_until__gte=today, retention_until__lte=today + timedelta(days=7)
    ).count()
    open_reports = LostReport.objects.filter(status="open").count()
    pending_matches = MatchSuggestion.objects.actionable().count()
    returned_month = Handover.objects.filter(
        handed_at__month=today.month, handed_at__year=today.year
    ).count()

    storage_url = reverse("storage_item_list")
    reports_url = reverse("reports_lost_list")
    matches_url = reverse("reports_match_review")

    metrics = [
        {"label": _("Items in storage"), "value": active_items.count(),
         "icon": "ti-archive", "href": storage_url},
        {"label": _("Expiring within 7 days"), "value": expiring,
         "icon": "ti-alarm", "href": f"{storage_url}?filter=expiring"},
        {"label": _("Open lost reports"), "value": open_reports,
         "icon": "ti-flag", "href": f"{reports_url}?status=open"},
        {"label": _("Pending match suggestions"), "value": pending_matches,
         "icon": "ti-puzzle", "href": matches_url},
        {"label": _("Items returned this month"), "value": returned_month,
         "icon": "ti-arrow-back-up", "href": f"{storage_url}?filter=returned"},
    ]

    # --- Doughnut: items in storage grouped by category --------------------
    category_counts = {
        row["category_id"]: row["total"]
        for row in active_items.values("category_id").annotate(total=Count("id"))
    }
    category_rows = []
    for cat in Category.objects.all():  # canonical order; label in UI language
        total = category_counts.get(cat.pk, 0)
        if total:
            category_rows.append({"label": cat.localized_name(lang), "value": total})

    # --- Horizontal bar: top 10 locations of lost reports ------------------
    top_locations = (
        LostReport.objects.exclude(status="cancelled")
        .filter(location__isnull=False)
        .values("location_id")
        .annotate(total=Count("id"))
        .order_by("-total")[:10]
    )
    locations = {
        row.pk: row
        for row in Location.objects.filter(
            pk__in=[entry["location_id"] for entry in top_locations]
        )
    }
    location_rows = [
        {
            "label": locations[entry["location_id"]].display(lang),
            "value": entry["total"],
        }
        for entry in top_locations
    ]

    # --- Horizontal bar: storage items grouped by retention outlook --------
    # Buckets by days left until retention_until: overdue / <=7 / 8-14 /
    # 15-30 / >30. All in-storage rows participate, so the buckets always
    # sum up to the "Items in storage" metric above.
    retention_rows = [
        {"label": _("Overdue"), "value": 0, "tone": "gold"},
        {"label": _("Within 7 days"), "value": 0, "tone": "navy"},
        {"label": _("8-14 days"), "value": 0, "tone": "navy"},
        {"label": _("15-30 days"), "value": 0, "tone": "navy"},
        {"label": _("Over 30 days"), "value": 0, "tone": "navy"},
    ]
    retention_chart = {
        "labels": [row["label"] for row in retention_rows],
        "values": [row["value"] for row in retention_rows],
        "tones": [row["tone"] for row in retention_rows],
    }
    for deadline in active_items.values_list("retention_until", flat=True):
        days_left = (deadline - today).days
        if days_left < 0:
            retention_rows[0]["value"] += 1
        elif days_left <= 7:
            retention_rows[1]["value"] += 1
        elif days_left <= 14:
            retention_rows[2]["value"] += 1
        elif days_left <= 30:
            retention_rows[3]["value"] += 1
        else:
            retention_rows[4]["value"] += 1
    retention_chart["values"] = [row["value"] for row in retention_rows]

    # --- Line: storage flow over the last 8 weeks (received vs. left) ------
    this_monday = today - timedelta(days=today.weekday())
    flow_weeks = [this_monday - timedelta(weeks=offset) for offset in range(7, -1, -1)]
    received_by_week = {
        row["week"].date(): row["total"]
        for row in StoredItem.objects.annotate(week=TruncWeek("received_at"))
        .values("week")
        .annotate(total=Count("id"))
    }
    returned_by_week = {
        row["week"].date(): row["total"]
        for row in Handover.objects.annotate(week=TruncWeek("handed_at"))
        .values("week")
        .annotate(total=Count("id"))
    }
    disposed_by_week = {
        row["week"].date(): row["total"]
        for row in ItemStatusLog.objects.filter(new_status="disposed")
        .annotate(week=TruncWeek("created_at"))
        .values("week")
        .annotate(total=Count("id"))
    }
    week_rows = [
        {
            "label": week.strftime("%d.%m"),
            "received": received_by_week.get(week, 0),
            "returned": returned_by_week.get(week, 0),
            "disposed": disposed_by_week.get(week, 0),
        }
        for week in flow_weeks
    ]
    flow_chart = {
        "labels": [row["label"] for row in week_rows],
        "received": [row["received"] for row in week_rows],
        "returned": [row["returned"] for row in week_rows],
        "disposed": [row["disposed"] for row in week_rows],
        "received_label": _("Received"),
        "returned_label": _("Returned"),
        "disposed_label": _("Disposed"),
    }

    return render(request, "dashboard/dashboard.html", {
        "metrics": metrics,
        "category_rows": category_rows,
        "category_chart": {
            "labels": [row["label"] for row in category_rows],
            "values": [row["value"] for row in category_rows],
        },
        "location_rows": location_rows,
        "location_chart": {
            "labels": [row["label"] for row in location_rows],
            "values": [row["value"] for row in location_rows],
        },
        "retention_rows": retention_rows,
        "retention_chart": retention_chart,
        "week_rows": week_rows,
        "flow_chart": flow_chart,
    })


# ---------------------------------------------------------------------------
# Storage pages (requirement 4 of the M5 web UI brief + CSV export)
# ---------------------------------------------------------------------------

def _ui_lang(request: HttpRequest) -> str:
    """Active interface language restricted to the supported set."""
    lang = getattr(request, "LANGUAGE_CODE", "uz") or "uz"
    return lang if lang in ("uz", "ru", "en") else "uz"


_DATE_PARAM = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_date_param(raw: str) -> tuple:
    """Parse one optional ``date_from``/``date_to`` GET value.

    Returns ``(date, True)`` for a real date or empty input, and
    ``(None, False)`` for malformed input so the caller can flash a hint
    and silently drop the broken half of the range.
    """
    raw = (raw or "").strip()
    if not raw:
        return None, True
    if _DATE_PARAM.match(raw):
        try:
            return date.fromisoformat(raw), True
        except ValueError:
            pass
    return None, False


def _date_range_or_flash(request: HttpRequest) -> tuple:
    """Shared date-range parsing for the list filters.

    Flash + drop only the malformed value; the valid half still filters.
    """
    date_from, ok_from = _parse_date_param(request.GET.get("date_from"))
    date_to, ok_to = _parse_date_param(request.GET.get("date_to"))
    if not (ok_from and ok_to):
        messages.error(request, _("Enter dates in YYYY-MM-DD format."))
        date_from = date_from if ok_from else None
        date_to = date_to if ok_to else None
    return date_from, date_to


def _echo_range(date_from, date_to) -> dict:
    """Template echo values for the two date inputs (ISO strings)."""
    return {
        "date_from": date_from.isoformat() if date_from else "",
        "date_to": date_to.isoformat() if date_to else "",
    }


def _status_labels() -> dict:
    """Translated labels for StoredItem statuses.

    The choice tuples in models stay untranslated so migrations keep
    matching exactly; translation happens here at render time only.
    """
    return {
        "in_storage": _("In storage"),
        "returned": _("Returned"),
        "disposed": _("Disposed"),
        "transferred": _("Transferred"),
    }


def _lost_status_labels() -> dict:
    """Translated labels for LostReport statuses (render-time only, same
    pattern as ``_status_labels``)."""
    return {
        "open": _("Open"),
        "matched": _("Matched"),
        "returned": _("Returned"),
        "expired": _("Expired"),
        "cancelled": _("Cancelled"),
    }


def _found_status_labels() -> dict:
    """Translated labels for FoundReport statuses (render-time only)."""
    return {
        "open": _("Open"),
        "registered": _("Registered"),
        "returned": _("Returned"),
        "cancelled": _("Cancelled"),
    }


_MAX_PHOTO_BYTES = 5 * 1024 * 1024
# Real image format (as detected by Pillow) -> extension the file is stored under.
_PHOTO_FORMATS = {"JPEG": "jpg", "PNG": "png"}
# Media the office panel may serve: images only, never HTML/SVG/scripts.
_SERVABLE_MEDIA_SUFFIXES = {".jpg", ".jpeg", ".png"}


def _verified_photo(upload) -> ContentFile | None:
    """Return the upload as a safely named image file, or None if it is not one.

    The browser-supplied ``content_type`` and file name are attacker
    controlled, so neither is trusted: Pillow must recognise the bytes as a
    real JPEG/PNG, and the stored name is a random UUID with the extension of
    the detected format (an ``x.html`` labelled ``image/png`` is rejected).
    """
    from PIL import Image, UnidentifiedImageError

    try:
        upload.seek(0)
        with Image.open(upload) as image:
            image_format = image.format
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        return None
    extension = _PHOTO_FORMATS.get(image_format)
    if extension is None:
        return None
    upload.seek(0)
    return ContentFile(upload.read(), name=f"{uuid.uuid4().hex}.{extension}")
SHELF_CODE_RE = re.compile(r"[A-Z]+\d*-\d{2}")


def _next_free_shelf_code() -> str:
    """Prepopulate the next free shelf code: highest row+serial onward.

    Codes follow ``ROW-NN`` (e.g. A1-01); the suggestion continues the
    highest serial in the lexicographically greatest occupied row, and
    skips codes that already exist.
    """
    best = None
    for code in StoredItem.objects.values_list("shelf_code", flat=True):
        matched = re.fullmatch(r"([A-Z]+\d*)-(\d+)", code)
        if matched:
            candidate = (matched.group(1), int(matched.group(2)))
            if best is None or candidate > best:
                best = candidate
    if best is None:
        return "A1-01"

    row, number = best
    next_number = number + 1 if number < 99 else 1
    proposed = f"{row}-{next_number:02d}"
    while StoredItem.objects.filter(shelf_code=proposed).exists() and next_number < 99:
        next_number += 1
        proposed = f"{row}-{next_number:02d}"
    return proposed


def _found_report_choices(lang: str) -> list:
    """Found reports that can still be shelved: physically handed to the
    office, still open, and not yet linked to a stored item."""
    reports = (
        FoundReport.objects.filter(
            custody="handed_to_office", status="open", stored_item__isnull=True
        )
        .select_related("reporter")
        .order_by("-created_at")[:100]
    )
    return [
        (
            report.pk,
            "#{0} · {1} ({2:%d.%m.%Y})".format(
                report.pk, report.title_in(lang), report.date_found
            ),
        )
        for report in reports
    ]


def _category_choices(lang: str) -> list:
    """Category options with the catch-all row ("Boshqalar") last."""
    categories = Category.objects.annotate(
        is_others=Case(
            When(name_uz__iexact="Boshqalar", then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        )
    ).order_by("is_others", "name_uz")
    return [(cat.pk, cat.localized_name(lang)) for cat in categories]


def _fetch_telegram_file(file_id: str) -> bytes | None:
    """Download a Telegram file by ``file_id`` through the Bot API.

    Report photos live on Telegram's servers; only their ``file_id``
    reference is stored locally. Returns the raw bytes, or None when the
    token/file is unavailable (the caller decides the fallback).
    """
    token = settings.BOT_TOKEN
    if not token or not file_id:
        return None
    try:
        info_request = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/getFile",
            data=json.dumps({"file_id": file_id}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(info_request, timeout=10) as response:
            info = json.loads(response.read().decode())
        file_path = (info.get("result") or {}).get("file_path")
        if not file_path:
            return None
        with urllib.request.urlopen(
            f"https://api.telegram.org/file/bot{token}/{file_path}", timeout=15
        ) as response:
            return response.read()
    except (OSError, ValueError):
        return None


def _report_photo_bytes(kind: str, report_id: int) -> bytes | None:
    """Photo bytes for a lost/found report: cached under MEDIA_ROOT after
    the first Bot API download, so later loads never touch Telegram."""
    cache_path = Path(settings.MEDIA_ROOT) / "report_photos" / f"{kind}-{report_id}.jpg"
    if cache_path.exists():
        return cache_path.read_bytes()
    model = {"found": FoundReport, "lost": LostReport}.get(kind)
    if model is None:
        return None
    file_id = (
        model.objects.filter(pk=report_id)
        .values_list("photo_file_id", flat=True)
        .first()
    )
    if not file_id:
        return None
    content = _fetch_telegram_file(file_id)
    if content is None:
        return None
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_bytes(content)
    return content


@staff_required
def report_photo(request: HttpRequest, kind: str, report_id: int) -> HttpResponse:
    """Bridge that shows report photos (stored on Telegram by file_id).

    Serves the cached copy after the first download; staff-only like the
    rest of the office UI.
    """
    content = _report_photo_bytes(kind, report_id)
    if content is None:
        raise Http404
    return HttpResponse(content, content_type="image/jpeg")


@staff_required
def storage_receive(request: HttpRequest) -> HttpResponse:
    """Requirement 3 — Receive item fast-entry form.

    Optional found-report link (which prefills title/description/category/
    color through ``storage_receive_prefill``), category, color, title,
    description, photo upload and a prepopulated *next free shelf code*
    suggestion. "Save & register" creates the StoredItem + the first
    ItemStatusLog entry; linking an open found report marks it registered.
    All parsing/validation lives here (no forms.py); on validation errors
    the form re-renders with the error list, field-keyed errors and the
    submitted values.
    """
    lang = _ui_lang(request)

    base_context = {
        "found_report_choices": _found_report_choices(lang),
        "category_choices": _category_choices(lang),
        "color_choices": [
            (clr.pk, clr.localized_name(lang))
            for clr in Color.objects.order_by("name_uz")
        ],
    }

    if request.method == "POST":
        title = (request.POST.get("title") or "").strip()
        description = (request.POST.get("description") or "").strip()
        shelf_code = (request.POST.get("shelf_code") or "").strip().upper()
        category_id = request.POST.get("category") or ""
        color_id = request.POST.get("color") or ""
        found_report_id = request.POST.get("found_report") or ""
        photo = request.FILES.get("photo")
        use_report_photo = bool(request.POST.get("use_report_photo"))

        errors = []
        field_errors = {}

        def add_error(field_id: str, message: str) -> None:
            errors.append(message)
            field_errors.setdefault(field_id, message)

        if not title:
            add_error("inputTitle", _("Title is required."))
        elif len(title) > 120:
            add_error("inputTitle", _("Title is too long (max 120 characters)."))
        if not description:
            add_error("inputDescription", _("Description is required."))
        if not shelf_code:
            add_error("inputShelf", _("Shelf code is required."))
        elif len(shelf_code) > 16:
            add_error("inputShelf", _("Shelf code is too long (max 16 characters)."))
        elif not SHELF_CODE_RE.fullmatch(shelf_code):
            add_error("inputShelf", _("Use the format A1-01."))

        category = None
        if category_id.isdigit() and (found := Category.objects.filter(pk=int(category_id)).first()):
            category = found
        if category is None:
            add_error("inputCategory", _("Choose a category."))

        color = None
        if color_id.isdigit() and (found := Color.objects.filter(pk=int(color_id)).first()):
            color = found
        if color is None:
            add_error("inputColor", _("Choose a color."))

        verified_photo = None
        if photo:
            if photo.size > _MAX_PHOTO_BYTES:
                add_error("inputPhoto", _("Photo must be at most 5 MB."))
            elif photo.content_type not in ("image/jpeg", "image/png") or (
                (verified_photo := _verified_photo(photo)) is None
            ):
                add_error("inputPhoto", _("Only JPG and PNG images are allowed."))

        if shelf_code and StoredItem.objects.filter(
            status="in_storage", shelf_code=shelf_code
        ).exists():
            add_error("inputShelf", _("Shelf code is already occupied."))

        found_report = None
        if found_report_id:
            if not found_report_id.isdigit():
                add_error("inputFoundReport", _("That found report does not exist."))
            else:
                found_report = FoundReport.objects.filter(pk=int(found_report_id)).first()
                if found_report is None:
                    add_error("inputFoundReport", _("That found report does not exist."))
                elif found_report.custody != "handed_to_office":
                    add_error(
                        "inputFoundReport",
                        _("Only reports handed to the office can be linked."),
                    )
                    found_report = None
                elif found_report.status != "open":
                    add_error("inputFoundReport", _("Only open found reports can be linked."))
                    found_report = None
                elif StoredItem.objects.filter(found_report_id=found_report.pk).exists():
                    add_error(
                        "inputFoundReport",
                        _("That found report is already linked to a stored item."),
                    )
                    found_report = None

        def render_errors() -> HttpResponse:
            return render(request, "storage/receive_form.html", {
                **base_context,
                "suggested_shelf": _next_free_shelf_code(),
                "error": " ".join(errors),
                "field_errors": field_errors,
                "submitted": {
                    "title": title,
                    "description": description,
                    "shelf_code": shelf_code,
                    "category": category_id,
                    "color": color_id,
                    "found_report": found_report_id,
                    "use_report_photo": use_report_photo,
                },
            })

        if errors:
            return render_errors()

        # Photo priority: an explicitly ticked "use the report photo" wins;
        # otherwise an uploaded file is used; a linked report's photo is the
        # legacy fallback when the staff member did not upload anything.
        # The Telegram download happens BEFORE the transaction so a slow Bot
        # API call never holds the SQLite write lock.
        report_bytes = None
        if found_report and found_report.photo_file_id and (use_report_photo or not photo):
            report_bytes = _fetch_telegram_file(found_report.photo_file_id)
            if not report_bytes:
                messages.warning(
                    request,
                    _("Couldn't copy the report photo — upload it manually."),
                )

        # Everything below succeeds or fails together: the item, its first
        # audit row, the found-report status and the re-pointed suggestions.
        # The partial unique constraint on in-storage shelf codes (and the
        # one-to-one found-report link) turn a concurrent double booking
        # into an IntegrityError instead of two items on one shelf.
        try:
            with transaction.atomic():
                item = StoredItem(
                    title=title,
                    description=description,
                    category=category,
                    color=color,
                    shelf_code=shelf_code,
                    received_by=request.user,
                )
                if found_report:
                    item.found_report = found_report
                if report_bytes:
                    item.photo.save(
                        f"from-report-{found_report.pk}.jpg",
                        ContentFile(report_bytes),
                        save=False,
                    )
                elif verified_photo is not None:
                    item.photo.save(verified_photo.name, verified_photo, save=False)
                item.save()  # auto_now_add received_at + retention from the category

                ItemStatusLog.objects.create(
                    item=item,
                    old_status="in_storage",
                    new_status="in_storage",
                    staff=request.user,
                    note=_("Item registered."),
                )

                newly_registered = bool(found_report and found_report.status == "open")
                if newly_registered:
                    found_report.status = "registered"
                    found_report.save()
                if found_report:
                    # Matches made while the finder still held the item carry
                    # only the found-report source. Point the live ones
                    # (pending and confirmed) at the freshly received item so
                    # a later confirmation and the handover both resolve the
                    # physical object.
                    found_report.match_suggestions.filter(
                        status__in=("suggested", "confirmed"), stored_item__isnull=True
                    ).update(stored_item=item)
        except IntegrityError:
            if StoredItem.objects.filter(status="in_storage", shelf_code=shelf_code).exists():
                add_error("inputShelf", _("Shelf code is already occupied."))
            else:
                add_error(
                    "inputFoundReport",
                    _("That found report is already linked to a stored item."),
                )
            return render_errors()

        if newly_registered:
            # After the commit: a slow or failing Bot API call never holds
            # the write lock and can never undo the registration.
            notify_registered(found_report, item)

        messages.success(request, _("Item registered."))
        if request.POST.get("save_and_add"):
            return redirect("storage_receive")
        return redirect("storage_item_detail", item_id=item.pk)

    return render(request, "storage/receive_form.html", {
        **base_context,
        "suggested_shelf": _next_free_shelf_code(),
    })


@staff_required
def storage_shelf_check(request: HttpRequest) -> JsonResponse:
    """Availability probe used by the receive form's shelf-code input."""
    code = (request.GET.get("code") or "").strip().upper()
    exists = bool(code) and StoredItem.objects.filter(
        status="in_storage", shelf_code=code
    ).exists()
    return JsonResponse({"code": code, "exists": exists, "available": not exists})



@staff_required
def storage_receive_prefill(request: HttpRequest, report_id: int) -> JsonResponse:
    """JSON payload for the receive page's found-report selector.

    Consumed by the page's vanilla JS on selection change: fills the
    title/description/category/color inputs AND populates the report
    details card (no forms.py, no JS frameworks — a plain GET endpoint).
    """
    lang = _ui_lang(request)
    report = get_object_or_404(
        FoundReport.objects.select_related("category", "color", "location", "reporter"),
        pk=report_id,
    )
    found_status_labels = {
        "open": _("Open"),
        "registered": _("Registered"),
        "returned": _("Returned"),
        "cancelled": _("Cancelled"),
    }
    return JsonResponse({
        "title": report.title_in(lang),
        "description": report.description_in(lang),
        "category": report.category_id,
        "color": report.color_id,
        # The title is kept in three language streams — show all of them
        "title_uz": report.title_in("uz"),
        "title_en": report.title_in("en"),
        "title_ru": report.title_in("ru"),
        "description_uz": report.description_in("uz"),
        "description_en": report.description_in("en"),
        "description_ru": report.description_in("ru"),
        # Display-only extras for the report details card
        "category_name": report.category.localized_name(lang),
        "color_name": report.color.localized_name(lang) if report.color else "",
        "location_name": report.location.display(lang),
        "date_found": report.date_found.strftime("%d.%m.%Y"),
        "custody": _(report.get_custody_display()),
        "status_label": found_status_labels.get(report.status, report.status),
        "reporter": report.reporter.display_name,
        "finder_contact_allowed": report.finder_contact_allowed,
        "created_at": timezone.localtime(report.created_at).strftime("%d.%m.%Y %H:%M"),
        "photo_url": (
            reverse("report_photo", kwargs={"kind": "found", "report_id": report.pk})
            if report.photo_file_id
            else ""
        ),
    })


@staff_required
def media_file(request: HttpRequest, file_path: str) -> HttpResponse:
    """Serve user-uploaded media (item photos) to staff only.

    Whitenoise serves hashed STATIC assets only; media lives outside
    STATIC_ROOT, so the office panel fetches it through this gated view
    (django's serve() guards against path traversal). Only image files are
    served: a stray HTML/SVG file under MEDIA_ROOT would otherwise run as a
    page on the office origin.
    """
    if Path(file_path).suffix.lower() not in _SERVABLE_MEDIA_SUFFIXES:
        raise Http404
    return static_serve(request, file_path, document_root=str(settings.MEDIA_ROOT))


@staff_required
def storage_item_list(request: HttpRequest) -> HttpResponse:
    """Storage inventory — dense filterable table (list view).

    GET parameters: q, status, category, shelf, received, expiring, page.
    Dashboard cards deep-link here with ?filter=expiring / ?filter=returned.
    All parsing happens inside this view (no forms.py); the template
    renders only what the "rows" list contains.
    """
    lang = _ui_lang(request)
    today = timezone.localdate()

    status = request.GET.get("status") or ""
    dashboard_filter = request.GET.get("filter") or ""
    if dashboard_filter == "returned" and not status:
        status = "returned"
    if status not in ("in_storage", "returned", "disposed", "transferred", "all"):
        status = "in_storage"

    expiring_on = bool(request.GET.get("expiring"))
    if dashboard_filter == "expiring" and not request.GET.get("status"):
        expiring_on = True

    query = (request.GET.get("q") or "").strip()
    category_id = request.GET.get("category") or ""
    shelf = (request.GET.get("shelf") or "").strip()
    received = request.GET.get("received") or ""
    date_from, date_to = _date_range_or_flash(request)

    items = StoredItem.objects.select_related("category", "color", "received_by", "found_report")
    if status != "all":
        items = items.filter(status=status)

    if query:
        items = items.filter(
            Q(title__icontains=query)
            | Q(description__icontains=query)
            | Q(shelf_code__icontains=query)
        )
    if category_id.isdigit():
        items = items.filter(category_id=int(category_id))
    if shelf:
        items = items.filter(shelf_code=shelf)
    # Quick presets apply only when the staff member typed no explicit
    # date range — the explicit value always wins.
    if not (date_from or date_to):
        if received == "today":
            items = items.filter(received_at__date=today)
        elif received == "week":
            items = items.filter(received_at__date__gte=today - timedelta(days=7))
        elif received == "month":
            items = items.filter(received_at__date__gte=today.replace(day=1))
    else:
        received = ""
    if date_from:
        items = items.filter(received_at__date__gte=date_from)
    if date_to:
        items = items.filter(received_at__date__lte=date_to)
    if expiring_on:
        items = items.filter(retention_until__lte=today + timedelta(days=7))

    items = items.order_by("-received_at")

    paginator = Paginator(items, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    week_ahead = today + timedelta(days=7)
    labels = _status_labels()
    rows = [
        {
            "item": item,
            "status_label": labels[item.status],
            "expiring": item.status == "in_storage" and item.retention_until <= week_ahead,
            "category_name": item.category.localized_name(lang),
            "color_name": item.color.localized_name(lang),
        }
        for item in page_obj
    ]

    params = request.GET.copy()
    if "page" in params:
        del params["page"]
    qstring = f"{params.urlencode()}&" if params else ""

    return render(request, "storage/item_list.html", {
        "rows": rows,
        "page_obj": page_obj,
        "total_count": paginator.count,
        "qstring": qstring,
        "has_filters": bool(query or category_id or shelf or received or expiring_on
                            or date_from or date_to or status != "in_storage"),
        "status": status,
        "query": query,
        "expiring_on": expiring_on,
        "received": received,
        **_echo_range(date_from, date_to),
        "selected_category": category_id,
        "selected_shelf": shelf,
        "category_choices": [
            (cat.pk, cat.localized_name(lang))
            for cat in Category.objects.order_by("name_uz")
        ],
        "shelves": StoredItem.objects.values_list("shelf_code", flat=True).distinct().order_by("shelf_code")[:100],
        "export_url": f"{reverse('storage_export_csv')}?{urlencode({'status': status})}",
        # Bonus 1: QR labels for the in-storage rows on this page.
        "labels_url": (
            f"{reverse('storage_labels')}?"
            + urlencode({"ids": ",".join(str(r["item"].pk) for r in rows if r["item"].status == "in_storage")})
            if any(r["item"].status == "in_storage" for r in rows) else ""
        ),
    })


@staff_required
def storage_export_csv(request: HttpRequest) -> HttpResponse:
    """Requirement 8 — "Export Monthly Inventory (CSV)".

    Exports the items RECEIVED in the chosen month (default: current one).
    The export is **status-aware**: it defaults to the physical inventory
    (``in_storage``) and accepts ``status=returned|disposed|transferred|all``
    as an explicit override, so the file matches the list the staff member
    is looking at. Headers follow the interface language; the file is UTF-8
    with a BOM so Excel opens it correctly, and the file name carries the
    month it covers.
    """
    lang = _ui_lang(request)
    today = timezone.localdate()

    normalized = request.GET.get("month") or today.strftime("%Y-%m")
    matched = re.fullmatch(r"(\d{4})-(\d{1,2})", normalized)
    if matched:
        year, month = int(matched.group(1)), int(matched.group(2))
    else:
        year, month = today.year, today.month
    if not 1 <= month <= 12 or not 2000 <= year <= 2100:
        year, month = today.year, today.month

    status = request.GET.get("status") or "in_storage"
    if status not in ("in_storage", "returned", "disposed", "transferred", "all"):
        status = "in_storage"

    # The month is a local-time month: a row received at 23:30 UTC on the
    # last day of the month belongs to the next local day/month.
    start = timezone.make_aware(datetime(year, month, 1))
    end = timezone.make_aware(
        datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
    )
    items = StoredItem.objects.filter(received_at__gte=start, received_at__lt=end)
    if status != "all":
        items = items.filter(status=status)
    items = items.select_related("category", "color").order_by("received_at")

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="inventory-{year:04d}-{month:02d}.csv"'
    )
    response.write("\ufeff")  # BOM so Excel detects UTF-8
    writer = csv.writer(response)
    writer.writerow([
        _("Shelf"), _("Title"), _("Category"), _("Color"),
        _("Received date"), _("Retention until"), _("Status"),
    ])
    labels = _status_labels()
    for item in items:
        writer.writerow([
            item.shelf_code,
            item.title,
            item.category.localized_name(lang),
            item.color.localized_name(lang),
            timezone.localtime(item.received_at).strftime("%d.%m.%Y"),
            item.retention_until.strftime("%d.%m.%Y"),
            labels[item.status],
        ])
    return response


@staff_required
def storage_item_detail(request: HttpRequest, item_id: int) -> HttpResponse:
    """Item detail — split layout (requirement 4, detail view).

    Left card: photo + basic details. Right column: status history timeline
    (ItemStatusLog audit trail) and the Match Suggestions block. The three
    action buttons: "Return" jumps to the handover form (requirement 6 — a
    return must record the receiver, so it is not a bare status switch),
    "Dispose" and "Transfer" open confirm modals and POST ``action`` here.

    POST handling (dispose/transfer): guards — only in-storage items can
    change; the note is mandatory — then saves the new status and writes an
    ItemStatusLog entry attributed to the acting staff member.
    """
    item = get_object_or_404(
        StoredItem.objects.select_related("category", "color", "received_by", "found_report__reporter"),
        pk=item_id,
    )

    if request.method == "POST":
        action = request.POST.get("action") or ""
        if action in ("dispose", "transfer") and item.status == "in_storage":
            note = (request.POST.get("note") or "").strip()
            if not note:
                messages.error(request, _("Note is required for this action."))
            else:
                new_status = "disposed" if action == "dispose" else "transferred"
                old_status = item.status
                item.status = new_status
                item.save()
                ItemStatusLog.objects.create(
                    item=item, old_status=old_status, new_status=new_status,
                    staff=request.user, note=note,
                )
                messages.success(
                    request,
                    _("Item marked as transferred.")
                    if action == "transfer"
                    else _("Item marked as disposed."),
                )
        else:
            messages.error(request, _("Only items in storage can be disposed or transferred."))
        return redirect("storage_item_detail", item_id=item.pk)

    lang = _ui_lang(request)
    labels = _status_labels()
    today = timezone.localdate()

    timeline = [
        {
            "old_status": entry.old_status,
            "new_status": entry.new_status,
            "from": labels.get(entry.old_status, entry.old_status),
            "to": labels.get(entry.new_status, entry.new_status),
            "staff": entry.staff.get_username() if entry.staff_id else "worker",
            "note": entry.note,
            "created_at": entry.created_at,
        }
        for entry in item.status_logs.select_related("staff")
    ]

    suggestions = [
        {
            "score": suggestion.score,
            "report_title": suggestion.lost_report.title_in(lang),
            "created_at": suggestion.created_at,
        }
        for suggestion in item.match_suggestions.select_related("lost_report")
    ]

    return render(request, "storage/item_detail.html", {
        "item": item,
        "status_label": labels.get(item.status, item.status),
        "is_expiring": item.status == "in_storage" and item.retention_until <= today + timedelta(days=7),
        "is_expired": item.status == "in_storage" and item.retention_until < today,
        "category_name": item.category.localized_name(lang),
        "color_name": item.color.localized_name(lang),
        "found_report_title": item.found_report.title_in(lang) if item.found_report else "",
        "timeline": timeline,
        "suggestions": suggestions,
        "match_review_url": reverse("reports_match_review"),
    })


@staff_required
def storage_handover(request: HttpRequest, item_id: int) -> HttpResponse:
    """Requirement 6 — the handover act (return an item to its owner).

    A return must record WHO took the item, so the form captures the
    receiver's full name plus the last 4 digits of their ID document
    (kept only in the confidential Handover record — never on the item,
    its log or the reports). A successful save flips the item to
    ``returned``, writes the audit entry and closes the linked found
    report — and the matched lost claim, when one was confirmed.
    """
    item = get_object_or_404(
        StoredItem.objects.select_related(
            "category", "color", "received_by",
            "found_report", "found_report__reporter",
        ),
        pk=item_id,
    )
    if item.status != "in_storage" or hasattr(item, "handover"):
        messages.warning(request, _("Only items in storage can be handed over."))
        return redirect("storage_item_detail", item_id=item.pk)

    # An identity claim confirmed in match review pre-resolves the receiver
    # (claimant of the lost report); otherwise the finder's record is used.
    claim = (
        item.match_suggestions.select_related("lost_report__reporter")
        .filter(status="confirmed")
        .order_by("-reviewed_at", "-created_at")
        .first()
    )
    claim_report = claim.lost_report if claim else None
    # Only a confirmed claim names the receiver. The finder of a found report
    # is *not* the person picking the item up, so never prefill them.
    receiver_name = claim_report.reporter.display_name if claim_report else ""
    id_last4 = ""
    note = ""

    if request.method == "POST":
        receiver_name = (request.POST.get("receiver_name") or "").strip()
        id_last4 = (request.POST.get("id_last4") or "").strip()
        note = (request.POST.get("note") or "").strip()
        if not receiver_name:
            messages.error(request, _("Receiver name is required."))
        elif not re.fullmatch(r"[0-9]{4}", id_last4):
            messages.error(request, _(
                "Enter the last 4 digits of the receiver's ID document."
            ))
        else:
            with transaction.atomic():
                handover = Handover.objects.create(
                    stored_item=item,
                    lost_report=claim_report,
                    receiver_name=receiver_name,
                    receiver_id_last4=id_last4,
                    staff=request.user,
                    note=note,
                )
                item.status = "returned"
                item.save()
                ItemStatusLog.objects.create(
                    item=item,
                    old_status="in_storage",
                    new_status="returned",
                    staff=request.user,
                    note=note or _("Item handed to the receiver."),
                )
                if item.found_report and item.found_report.status == "registered":
                    linked = item.found_report
                    linked.status = "returned"
                    linked.save()
                if claim_report and claim_report.status in ("open", "matched"):
                    claim_report.status = "returned"
                    claim_report.save()
            # Tell the claimant the item left the office (no-op without
            # a bot token / reachable reporter).
            notify_handover(handover)
            messages.success(request, _("Item returned to the receiver."))
            return redirect("storage_item_detail", item_id=item.pk)

    lang = _ui_lang(request)
    labels = _status_labels()
    linked = item.found_report
    report_streams = (
        {
            "uz": linked.title_in("uz"),
            "en": linked.title_in("en"),
            "ru": linked.title_in("ru"),
        }
        if linked
        else {}
    )
    if claim_report is not None:
        reporter_name = claim_report.reporter.display_name
    else:
        reporter_name = ""

    return render(request, "storage/handover_form.html", {
        "item": item,
        "status_label": labels.get(item.status, item.status),
        "category_name": item.category.localized_name(lang),
        "color_name": item.color.localized_name(lang),
        "report_streams": report_streams,
        "reporter_name": reporter_name,
        "has_prefill": bool(receiver_name),
        "receiver_name": receiver_name,
        "id_last4": id_last4,
        "note": note,
        "back_url": reverse("storage_item_detail", args=[item.pk]),
    })


# ---------------------------------------------------------------------------
# Reports pages (placeholders until their mini milestone)
# ---------------------------------------------------------------------------

@staff_required
def reports_lost_list(request: HttpRequest) -> HttpResponse:
    """Lost reports — filterable list (section 4.2 of the course brief).

    GET parameters: q, status, category, location, page. The dashboard
    "Open lost reports" card deep-links here with ``?status=open``.
    The listing is search-plus-filters only; all parsing lives in this
    view function (no forms.py) and the template renders ``rows``.
    """
    lang = _ui_lang(request)

    status = request.GET.get("status") or "all"
    if status not in ("open", "matched", "returned", "expired", "cancelled", "all"):
        status = "all"

    query = (request.GET.get("q") or "").strip()
    category_id = request.GET.get("category") or ""
    location_id = request.GET.get("location") or ""
    date_from, date_to = _date_range_or_flash(request)

    reports = (
        LostReport.objects.select_related("category", "color", "reporter", "location")
        .annotate(
            suggested_count=Count(
                "match_suggestions",
                filter=Q(match_suggestions__status="suggested"),
                distinct=True,
            )
        )
        .order_by("-date_lost", "-created_at")
    )
    if status != "all":
        reports = reports.filter(status=status)
    if query:
        # Search what the table can *show*: canonical text plus every
        # language stream, so a term visible on any UI language also
        # finds its report (ru visitors type the translated title).
        reports = reports.filter(
            Q(title__icontains=query) | Q(description__icontains=query)
            | Q(title_uz__icontains=query) | Q(title_en__icontains=query)
            | Q(title_ru__icontains=query)
            | Q(description_uz__icontains=query) | Q(description_en__icontains=query)
            | Q(description_ru__icontains=query)
        )
    if category_id.isdigit():
        reports = reports.filter(category_id=int(category_id))
    if location_id.isdigit():
        reports = reports.filter(location_id=int(location_id))
    if date_from:
        reports = reports.filter(date_lost__gte=date_from)
    if date_to:
        reports = reports.filter(date_lost__lte=date_to)

    paginator = Paginator(reports, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    labels = _lost_status_labels()
    rows = [
        {
            "report": report,
            # Title/description follow the UI language exactly like the
            # category/color columns; blank streams fall back to the
            # canonical original text (title_in/description_in).
            "title_ui": report.title_in(lang),
            "description_ui": report.description_in(lang),
            "status_label": labels.get(report.status, report.status),
            "category_name": report.category.localized_name(lang),
            "color_name": report.color.localized_name(lang) if report.color else "",
            "location_name": report.location.display(lang) if report.location else "",
            "suggested_count": report.suggested_count,
        }
        for report in page_obj
    ]

    params = request.GET.copy()
    if "page" in params:
        del params["page"]
    qstring = f"{params.urlencode()}&" if params else ""

    return render(request, "reports/lost_list.html", {
        "rows": rows,
        "page_obj": page_obj,
        "total_count": paginator.count,
        "has_filters": bool(query or category_id or location_id or date_from
                            or date_to or status != "all"),
        "status": status,
        "query": query,
        "selected_category": category_id,
        "selected_location": location_id,
        **_echo_range(date_from, date_to),
        "category_choices": [
            (cat.pk, cat.localized_name(lang))
            for cat in Category.objects.order_by("name_uz")
        ],
        "location_choices": [
            (loc.pk, loc.display(lang))
            for loc in Location.objects.order_by("building_uz", "area_uz")
        ],
    })


@staff_required
def reports_found_list(request: HttpRequest) -> HttpResponse:
    """Found reports — filterable office table.

    Every found report is listed regardless of custody: ``handed_to_office``
    rows are the ones staff can receive into storage, while
    ``kept_by_finder`` rows stay visible so the office can mediate the
    return and share the finder's contact only when consent was given.
    """
    lang = _ui_lang(request)

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "mark_handed":
            report = get_object_or_404(
                FoundReport, pk=request.POST.get("report_id") or 0
            )
            if report.custody != "kept_by_finder" or report.status != "open":
                messages.info(
                    request,
                    _("Only open reports kept by the finder can change custody."),
                )
            else:
                report.custody = "handed_to_office"
                report.save(update_fields=["custody"])
                messages.success(request, _("Report marked as handed to the office."))
        else:
            messages.error(request, _("Unknown action."))
        return redirect(request.get_full_path() or "reports_found_list")

    status = request.GET.get("status") or "all"
    if status not in ("open", "registered", "returned", "cancelled", "all"):
        status = "all"

    custody = request.GET.get("custody") or "all"
    if custody not in ("handed_to_office", "kept_by_finder", "all"):
        custody = "all"

    query = (request.GET.get("q") or "").strip()
    category_id = request.GET.get("category") or ""
    date_from, date_to = _date_range_or_flash(request)

    reports = (
        FoundReport.objects.select_related(
            "category", "color", "reporter", "location", "stored_item"
        )
        .order_by("-date_found", "-created_at")
    )
    if status != "all":
        reports = reports.filter(status=status)
    if custody != "all":
        reports = reports.filter(custody=custody)
    if query:
        # Same rule as the lost list: search the canonical text plus every
        # language stream so a term visible in any UI language finds its row.
        reports = reports.filter(
            Q(title__icontains=query) | Q(description__icontains=query)
            | Q(title_uz__icontains=query) | Q(title_en__icontains=query)
            | Q(title_ru__icontains=query)
            | Q(description_uz__icontains=query) | Q(description_en__icontains=query)
            | Q(description_ru__icontains=query)
        )
    if category_id.isdigit():
        reports = reports.filter(category_id=int(category_id))
    if date_from:
        reports = reports.filter(date_found__gte=date_from)
    if date_to:
        reports = reports.filter(date_found__lte=date_to)

    paginator = Paginator(reports, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    labels = _found_status_labels()
    item_labels = _status_labels()
    rows = []
    for report in page_obj:
        item = getattr(report, "stored_item", None)
        rows.append({
            "report": report,
            "title_ui": report.title_in(lang),
            "description_ui": report.description_in(lang),
            "status_label": labels.get(report.status, report.status),
            "custody_label": (
                _("Handed to office") if report.custody == "handed_to_office"
                else _("Kept by finder")
            ),
            "category_name": report.category.localized_name(lang),
            "color_name": report.color.localized_name(lang) if report.color else "",
            "location_name": report.location.display(lang) if report.location else "",
            "stored_item": item,
            "item_status_label": item_labels.get(item.status, item.status) if item else "",
        })

    params = request.GET.copy()
    if "page" in params:
        del params["page"]
    qstring = f"{params.urlencode()}&" if params else ""

    return render(request, "reports/found_list.html", {
        "rows": rows,
        "page_obj": page_obj,
        "total_count": paginator.count,
        "has_filters": bool(query or category_id or date_from or date_to
                            or status != "all" or custody != "all"),
        "status": status,
        "custody": custody,
        "query": query,
        "selected_category": category_id,
        **_echo_range(date_from, date_to),
        "category_choices": [
            (cat.pk, cat.localized_name(lang))
            for cat in Category.objects.order_by("name_uz")
        ],
    })


# ---------------------------------------------------------------------------
# Telegram users (bot accounts) — read-only staff directory
# ---------------------------------------------------------------------------

@staff_required
def users_list(request: HttpRequest) -> HttpResponse:
    """Read-only directory of every Telegram user known to the bot.

    GET parameters: q, language, blocked, page. The office staff use this
    page to look up contact details and to see how many lost/found reports
    each account filed. Nothing here is editable: bot accounts are created
    by the bot itself, never by the office panel.
    """
    query = (request.GET.get("q") or "").strip()
    language = request.GET.get("language") or ""
    blocked = request.GET.get("blocked") or "all"
    if blocked not in ("yes", "no", "all"):
        blocked = "all"

    language_codes = [code for code, _label in settings.LANGUAGES]
    if language not in language_codes:
        language = ""

    users = TelegramUser.objects.annotate(
        lost_count=Count("lost_reports", distinct=True),
        found_count=Count("found_reports", distinct=True),
    ).order_by("-created_at", "-pk")

    if query:
        # A leading "@" is how people type Telegram handles; the stored
        # username never includes it.
        term = query[1:].strip() if query.startswith("@") else query
        if term:
            matches = (
                Q(display_name__icontains=term)
                | Q(username__icontains=term)
                | Q(phone__icontains=term)
                | Q(student_staff_id__icontains=term)
            )
            # Numeric terms also match the Telegram id. The length guard
            # keeps oversized input from overflowing SQLite's 64-bit int.
            if term.isdigit() and len(term) <= 18:
                matches |= Q(telegram_id=int(term))
            users = users.filter(matches)
    if language:
        users = users.filter(language=language)
    if blocked == "yes":
        users = users.filter(is_blocked=True)
    elif blocked == "no":
        users = users.filter(is_blocked=False)

    paginator = Paginator(users, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    language_labels = dict(settings.LANGUAGES)
    rows = [
        {
            "user": user,
            "lost_count": user.lost_count,
            "found_count": user.found_count,
            "language_label": language_labels.get(user.language, user.language),
        }
        for user in page_obj
    ]

    params = request.GET.copy()
    if "page" in params:
        del params["page"]
    qstring = f"{params.urlencode()}&" if params else ""

    return render(request, "users/user_list.html", {
        "rows": rows,
        "page_obj": page_obj,
        "total_count": paginator.count,
        "qstring": qstring,
        "has_filters": bool(query or language or blocked != "all"),
        "query": query,
        "language": language,
        "blocked": blocked,
        "language_choices": settings.LANGUAGES,
    })


def _suggestion_row(suggestion: MatchSuggestion, lang: str, labels: dict) -> dict:
    """Render-ready data for ONE match suggestion row (detail page and
    review queue share the same card via ``reports/_suggestion_row.html``)."""
    criteria_pins = {
        "color": _("Same color"),
        "temporal": _("Found within 14 days"),
        "building": _("Same building"),
        "area": _("Same area"),
        "words": _("Shared words"),
    }
    decision_labels = {
        "suggested": _("Suggested"),
        "confirmed": _("Confirmed"),
        "rejected": _("Rejected"),
    }
    item = suggestion.stored_item
    found = suggestion.found_report
    report = suggestion.lost_report
    can_decide = (
        suggestion.status == "suggested"
        and report.status in ("open", "matched")
        and (item is None or item.status == "in_storage")
        and (
            item is not None
            or (found is not None and found.status in ("open", "registered"))
        )
    )
    breakdown = [
        {"label": criteria_pins[key], "points": suggestion.score_breakdown.get(key)}
        for key in ("color", "temporal", "building", "area", "words")
        if suggestion.score_breakdown.get(key)
    ]
    return {
        "suggestion": suggestion,
        "decision_label": decision_labels.get(suggestion.status, suggestion.status),
        "item": item,
        "can_decide": can_decide,
        "item_status_label": labels.get(item.status, item.status) if item else "",
        "item_category": item.category.localized_name(lang) if item else "",
        "item_color": item.color.localized_name(lang) if item else "",
        "breakdown": breakdown,
        "shared_words": suggestion.score_breakdown.get("shared_words") or [],
    }


def _suggestion_rows(report, lang):
    """Render-ready data for the match review block of the detail page.

    Rows are ordered: pending decisions first, then confirmed, then
    rejected; each carries the numeric breakdown translated for the UI.
    """
    labels = _status_labels()
    suggestions = list(
        report.match_suggestions.select_related(
            "stored_item__category", "stored_item__color",
            "stored_item__found_report", "found_report", "reviewed_by",
        )
    )
    suggestions.sort(
        key=lambda s: (
            {"suggested": 0, "confirmed": 1, "rejected": 2}.get(s.status, 3),
            -s.score,
        )
    )
    return [_suggestion_row(s, lang, labels) for s in suggestions]


def _decide_suggestion(request: HttpRequest, suggestion: MatchSuggestion, action: str) -> bool:
    """Shared staff decision for one match suggestion.

    Used by the report detail page AND the review queue, so both behave
    identically. The state transition itself lives in
    ``matching.services.apply_decision`` because the Telegram bot applies
    the reporter's Yes/No answer through the very same function.
    Returns True when a new decision was recorded.
    """
    outcome = apply_decision(suggestion, action, reviewer=request.user)
    if outcome == OUTCOME_NOOP:
        # Confirming twice is a no-op; only fresh suggestions confirm.
        messages.info(request, _("This suggestion was already reviewed."))
        return False
    if outcome == OUTCOME_REPORT_CLOSED:
        messages.warning(
            request,
            _("This report is closed; its matches can no longer be changed."),
        )
        return False
    if outcome in (OUTCOME_ITEM_UNAVAILABLE, OUTCOME_SOURCE_UNAVAILABLE):
        messages.warning(request, _("This match is no longer available."))
        return False
    if outcome == OUTCOME_CONFIRMED:
        messages.success(request, _("Match confirmed - the handover form is pre-filled."))
        # Tell the lost reporter that the office confirmed the match and,
        # when the finder opted in, how to reach them.
        notify_match_confirmed(suggestion)
    else:
        messages.success(request, _("Suggestion rejected."))
    return True


@staff_required
def reports_lost_detail(request: HttpRequest, report_id: int) -> HttpResponse:
    """Lost report detail (section 4.2): report facts with trilingual
    streams plus the review block — confirm, reject or manually pick any
    stored item as a match.

    Confirming a suggestion sets the report to ``matched``; rejecting the
    last confirmed suggestion drops it back to ``open``. A confirmed match
    pre-resolves the handover receiver (M5.8 flow). Manual picks score the
    pair via the matching engine and remember ``created_by="staff"``.
    """
    report = get_object_or_404(
        LostReport.objects.select_related("category", "color", "reporter", "location"),
        pk=report_id,
    )
    lang = _ui_lang(request)

    if request.method == "POST":
        action = request.POST.get("action") or ""

        if action in ("confirm", "reject"):
            suggestion = report.match_suggestions.filter(
                pk=request.POST.get("suggestion_id") or 0
            ).select_related("lost_report", "reviewed_by").first()
            if suggestion is None:
                messages.error(request, _("No such suggestion for this report."))
            else:
                _decide_suggestion(request, suggestion, action)
            return redirect("reports_lost_detail", report_id=report.pk)

        if action == "pick":
            if report.status not in ("open", "matched"):
                messages.error(request, _("Only open or matched reports accept new suggestions."))
            else:
                raw_id = (request.POST.get("stored_item") or "").strip()
                if not raw_id.isdigit():
                    messages.error(request, _("Choose an item from the shelf list."))
                else:
                    item = (
                        StoredItem.objects.filter(status="in_storage", pk=int(raw_id))
                        .select_related("category", "color", "found_report")
                        .first()
                    )
                    if item is None:
                        messages.error(request, _("Only items in storage can be matched."))
                    else:
                        breakdown = {"source": "staff_pick", **score_breakdown(report, item)}
                        try:
                            suggestion = MatchSuggestion.objects.create(
                                lost_report=report, stored_item=item, created_by="staff",
                                score=score_from_breakdown(breakdown),
                                score_breakdown=breakdown, status="suggested",
                            )
                        except IntegrityError:
                            messages.warning(
                                request, _("This item is already suggested for the report.")
                            )
                        else:
                            # Ask the reporter right away; the bot answer
                            # feeds the same decision service as this page.
                            notify_suggestion(suggestion)
                            messages.success(request, _("Suggestion created from the pick."))
            return redirect("reports_lost_detail", report_id=report.pk)

        messages.error(request, _("Unknown action."))
        return redirect("reports_lost_detail", report_id=report.pk)

    # ---- GET: assemble the page -----------------------------------------
    labels = _lost_status_labels()

    pick_choices = []
    if report.status in ("open", "matched"):
        existing_ids = list(report.match_suggestions.values_list("stored_item_id", flat=True))
        pick_choices = [
            (item.pk, f"{item.shelf_code} — {item.title} ({item.category.localized_name(lang)})")
            for item in StoredItem.objects.filter(status="in_storage")
            .select_related("category", "color")
            .exclude(pk__in=existing_ids)
            .order_by("shelf_code")[:100]
        ]

    return render(request, "reports/lost_detail.html", {
        "report": report,
        "status_label": labels.get(report.status, report.status),
        "category_name": report.category.localized_name(lang),
        "color_name": report.color.localized_name(lang) if report.color else "",
        "location_name": report.location.display(lang) if report.location else "",
        "reporter_name": report.reporter.display_name,
        "photo_url": reverse("report_photo", args=["lost", report.pk]) if report.photo_file_id else None,
        # The page heading and lead text follow the UI language, exactly like
        # the list rows (blank streams fall back to the canonical text).
        "title_ui": report.title_in(lang),
        "description_ui": report.description_in(lang),
        "title_streams": {
            code: report.title_in(code) for code in ("uz", "en", "ru")
        },
        "description_streams": {
            code: report.description_in(code) for code in ("uz", "en", "ru")
        },
        "suggestion_rows": _suggestion_rows(report, lang),
        "pick_choices": pick_choices,
        "pick_url": reverse("reports_lost_detail", args=[report.pk]),
        "back_url": reverse("reports_lost_list"),
    })


@staff_required
def reports_match_review(request: HttpRequest) -> HttpResponse:
    """Global match review queue (requirement 5).

    Defaults to the pending (``suggested``) decisions, grouped per lost
    report; the ``?status=`` filter also exposes confirmed, rejected or
    all decisions for transparency. POST applies the same confirm/reject
    semantics as the report detail page (``_decide_suggestion``) and
    redirects back to the same filter view.
    """
    lang = _ui_lang(request)

    if request.method == "POST":
        action = request.POST.get("action") or ""
        if action in ("confirm", "reject"):
            suggestion = MatchSuggestion.objects.filter(
                pk=request.POST.get("suggestion_id") or 0
            ).select_related("lost_report", "reviewed_by").first()
            if suggestion is None:
                messages.error(request, _("No such match suggestion."))
            else:
                _decide_suggestion(request, suggestion, action)
        else:
            messages.error(request, _("Unknown action."))
        return redirect(request.get_full_path())

    decision = request.GET.get("status") or "suggested"
    if decision not in ("suggested", "confirmed", "rejected", "all"):
        decision = "suggested"

    date_from, date_to = _date_range_or_flash(request)

    suggestions = MatchSuggestion.objects.select_related(
        "lost_report", "lost_report__reporter",
        "stored_item__category", "stored_item__color",
        "stored_item__found_report", "found_report", "reviewed_by",
    ).order_by(
        "-lost_report__date_lost", "-lost_report__id", "-score", "-created_at"
    )
    if decision == "suggested":
        suggestions = suggestions.actionable()
    elif decision != "all":
        suggestions = suggestions.filter(status=decision)
    if date_from:
        suggestions = suggestions.filter(lost_report__date_lost__gte=date_from)
    if date_to:
        suggestions = suggestions.filter(lost_report__date_lost__lte=date_to)

    paginator = Paginator(suggestions, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    labels = _status_labels()
    lost_labels = _lost_status_labels()
    groups = []
    for suggestion in page_obj:
        report = suggestion.lost_report
        if not groups or groups[-1]["report"].pk != report.pk:
            groups.append({
                "report": report,
                "title_ui": report.title_in(lang),
                "status_label": lost_labels.get(report.status, report.status),
                "date_lost": report.date_lost,
                "reporter_name": report.reporter.display_name,
                "rows": [],
            })
        groups[-1]["rows"].append(_suggestion_row(suggestion, lang, labels))

    params = request.GET.copy()
    if "page" in params:
        del params["page"]
    qstring = f"{params.urlencode()}&" if params else ""

    return render(request, "reports/match_review.html", {
        "groups": groups,
        "page_obj": page_obj,
        "total_count": paginator.count,
        "decision": decision,
        **_echo_range(date_from, date_to),
        "qstring": qstring,
        "post_url": request.get_full_path(),
    })


# ---------------------------------------------------------------------------
# Catalog pages (placeholders until their mini milestone)
# ---------------------------------------------------------------------------

@staff_required
def catalog_location_form(request: HttpRequest, location_id: int | None = None) -> HttpResponse:
    """Reference data — campus locations (requirement 7).

    One page does list + create/edit + delete; ``/catalog/locations/<id>/``
    opens the SAME page with the form prefilled for editing. ``building_uz``
    / ``area_uz`` are required; blank en/ru streams are auto-translated on
    save (``Location.save`` → ``apply_to_fields``). Deleting is refused
    while reports still reference the location (the FK is SET_NULL, so a
    plain delete would silently detach report history).
    """
    lang = _ui_lang(request)
    location = get_object_or_404(Location, pk=location_id) if location_id else None

    if request.method == "POST":
        action = (request.POST.get("action") or "save").strip()

        if action == "delete":
            if location is None:
                # Row buttons POST the id with action=delete on the list URL.
                location = get_object_or_404(Location, pk=request.POST.get("location_id") or 0)
            if (
                LostReport.objects.filter(location=location).exists()
                or FoundReport.objects.filter(location=location).exists()
            ):
                messages.error(
                    request, _("This location is referenced by reports and cannot be deleted.")
                )
            else:
                location.delete()
                messages.success(request, _("Location deleted."))
            return redirect("catalog_location_form")

        building = (request.POST.get("building_uz") or "").strip()
        area = (request.POST.get("area_uz") or "").strip()
        if not building or not area:
            messages.error(request, _("Building and area are required."))
        else:
            updates = {
                "building_uz": building,
                "area_uz": area,
                "building_en": (request.POST.get("building_en") or "").strip(),
                "area_en": (request.POST.get("area_en") or "").strip(),
                "building_ru": (request.POST.get("building_ru") or "").strip(),
                "area_ru": (request.POST.get("area_ru") or "").strip(),
            }
            target = location if location is not None else Location()
            for field, value in updates.items():
                setattr(target, field, value)
            try:
                target.save()
            except IntegrityError:
                messages.error(request, _("This building and area pair already exists."))
            else:
                if location is not None:
                    messages.success(request, _("Location updated."))
                else:
                    messages.success(request, _("Location created."))
                return redirect("catalog_location_form")
        return redirect("catalog_location_form")

    rows = [
        {
            "location": item,
            "building": item.localized_building(lang),
            "area": item.localized_area(lang),
            "report_count": item.report_count,
            "edit_url": reverse("catalog_location_edit", args=[item.pk]),
        }
        for item in Location.objects.annotate(
            report_count=Count("lost_reports", distinct=True)
            + Count("found_reports", distinct=True)
        )
    ]
    return render(request, "catalog/location_form.html", {
        "rows": rows,
        "total_count": len(rows),
        "location": location,
        "form_url": (
            reverse("catalog_location_edit", args=[location.pk])
            if location is not None else reverse("catalog_location_form")
        ),
    })


@staff_required
def catalog_category_form(request: HttpRequest, category_id: int | None = None) -> HttpResponse:
    """Reference data — item categories AND fixed colour list (req 7).

    One page, two sections: a category tab (list + trilingual name form +
    emoji + retention_days) and a color tab (list + trilingual name form).
    ``category_id`` opens the category form prefilled for editing; colors
    are edited through ``?color=<pk>`` (prefill) + ``save_color`` POST.
    Deletes are refused while any report or stored item references the
    row (all relevant FKs are PROTECT).
    """
    lang = _ui_lang(request)
    category = get_object_or_404(Category, pk=category_id) if category_id else None

    if request.method == "POST":
        action = (request.POST.get("action") or "save").strip()

        # ---- Colors ------------------------------------------------------
        if action in ("save_color", "delete_color"):
            if action == "delete_color":
                color = get_object_or_404(
                    Color, pk=request.POST.get("color_id") or 0
                )
                used = (
                    LostReport.objects.filter(color=color).exists()
                    or FoundReport.objects.filter(color=color).exists()
                    or StoredItem.objects.filter(color=color).exists()
                )
                if used:
                    messages.error(
                        request, _("This color is referenced by items or reports and cannot be deleted.")
                    )
                else:
                    color.delete()
                    messages.success(request, _("Color deleted."))
                return redirect("catalog_category_form")

            name = (request.POST.get("name_uz") or "").strip()
            if not name:
                messages.error(request, _("Colour name is required."))
            else:
                is_update = bool(request.POST.get("color_id"))
                updates = {
                    "name_uz": name,
                    "name_en": (request.POST.get("name_en") or "").strip(),
                    "name_ru": (request.POST.get("name_ru") or "").strip(),
                }
                target = (
                    Color.objects.get(pk=request.POST.get("color_id"))
                    if is_update else Color()
                )
                for field, value in updates.items():
                    setattr(target, field, value)
                try:
                    target.save()
                except IntegrityError:
                    messages.error(request, _("This color already exists."))
                else:
                    messages.success(
                        request, _("Color updated.") if is_update else _("Color created.")
                    )
                return redirect("catalog_category_form")

        # ---- Categories --------------------------------------------------
        if action == "delete":
            if category is None:
                # Row buttons POST the id with action=delete on the list URL.
                category = get_object_or_404(Category, pk=request.POST.get("category_id") or 0)
            used = (
                LostReport.objects.filter(category=category).exists()
                or FoundReport.objects.filter(category=category).exists()
                or StoredItem.objects.filter(category=category).exists()
            )
            if used:
                messages.error(
                    request, _("This category is referenced by items or reports and cannot be deleted.")
                )
            else:
                category.delete()
                messages.success(request, _("Category deleted."))
            return redirect("catalog_category_form")

        name = (request.POST.get("name_uz") or "").strip()
        emoji = ((request.POST.get("emoji") or "").strip() or None)
        raw_days = (request.POST.get("retention_days") or "").strip()
        if not name:
            messages.error(request, _("Category name is required."))
        elif not emoji:
            messages.error(request, _("An emoji is required."))
        elif not raw_days.isdigit() or not (1 <= int(raw_days) <= 365):
            messages.error(request, _("Retention must be a whole number of days between 1 and 365."))
        else:
            duplicate = Category.objects.filter(name_uz=name).exclude(
                pk=category.pk if category is not None else None
            )
            if duplicate.exists():
                messages.error(request, _("This category already exists."))
            else:
                updates = {
                    "name_uz": name,
                    "name_en": (request.POST.get("name_en") or "").strip(),
                    "name_ru": (request.POST.get("name_ru") or "").strip(),
                    "emoji": emoji,
                    "retention_days": int(raw_days),
                }
                target = category if category is not None else Category()
                for field, value in updates.items():
                    setattr(target, field, value)
                target.save()
                messages.success(
                    request, _("Category updated.") if category is not None
                    else _("Category created.")
                )
            return redirect("catalog_category_form")
        return redirect("catalog_category_form")

    # ---- GET: two render blocks -------------------------------------------
    color_edit = None
    raw_color = (request.GET.get("color") or "").strip()
    if raw_color.isdigit():
        color_edit = Color.objects.filter(pk=int(raw_color)).first()

    category_rows = [
        {
            "category": item,
            "name": item.localized_name(lang),
            "stored_count": item.stored_items.count(),
            "report_count": item.lost_reports.count() + item.found_reports.count(),
            "edit_url": reverse("catalog_category_edit", args=[item.pk]),
        }
        for item in Category.objects.all()
    ]
    color_rows = [
        {
            "color": item,
            "name": item.localized_name(lang),
            "usage_count": (
                item.stored_items.count() + item.lost_reports.count()
                + item.found_reports.count()
            ),
        }
        for item in Color.objects.all()
    ]
    return render(request, "catalog/category_form.html", {
        "category_rows": category_rows,
        "color_rows": color_rows,
        "total_count": len(category_rows) + len(color_rows),
        "category": category,
        "color": color_edit,
        "category_form_url": (
            reverse("catalog_category_edit", args=[category.pk])
            if category is not None else reverse("catalog_category_form")
        ),
        "color_form_url": reverse("catalog_category_form"),
    })


# ---------------------------------------------------------------------------
# Bonus 1 — printable QR shelf labels
# ---------------------------------------------------------------------------

# Upper bound for one bulk print run (one list page holds far fewer).
MAX_LABELS_PER_PRINT = 100


def _label_rows(request: HttpRequest, items) -> list:
    """One printable label per item: the QR code encodes the absolute URL of
    the item's office page, so scanning the sticker opens it (behind the
    staff login, like every office page)."""
    import segno

    rows = []
    for item in items:
        target = request.build_absolute_uri(reverse("storage_item_detail", args=[item.pk]))
        rows.append({
            "item": item,
            "target": target,
            "qr_svg": segno.make(target, error="m").svg_inline(
                scale=4, border=1, title=item.shelf_code
            ),
            "category": item.category.localized_name(_ui_lang(request)),
        })
    return rows


def _labels_response(request: HttpRequest, items, back_url: str, filename: str) -> HttpResponse:
    """The label preview page, or with ``?format=pdf`` the printable PDF
    (A4 sheets of 62 x 38 mm stickers, see ``office/label_pdf.py``)."""
    rows = _label_rows(request, items)
    if request.GET.get("format") == "pdf":
        from office.label_pdf import LabelData, build_labels_pdf

        keep_until_label = _("Keep until")
        pdf = build_labels_pdf([
            LabelData(
                target=row["target"],
                shelf_code=row["item"].shelf_code,
                title=row["item"].title,
                category=row["category"],
                item_id=row["item"].pk,
                received=timezone.localtime(row["item"].received_at).strftime("%d.%m.%Y"),
                keep_until_label=keep_until_label,
                keep_until=row["item"].retention_until.strftime("%d.%m.%Y"),
            )
            for row in rows
        ])
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="{filename}"'
        return response
    params = request.GET.copy()
    params["format"] = "pdf"
    return render(request, "storage/labels.html", {
        "labels": rows,
        "back_url": back_url,
        "pdf_url": f"{request.path}?{params.urlencode()}",
    })


@staff_required
def storage_item_label(request: HttpRequest, item_id: int) -> HttpResponse:
    """A single QR label: preview page, or the PDF with ``?format=pdf``."""
    item = get_object_or_404(StoredItem.objects.select_related("category"), pk=item_id)
    return _labels_response(
        request, [item],
        back_url=reverse("storage_item_detail", args=[item.pk]),
        filename=f"label-{re.sub(r'[^A-Za-z0-9_-]', '', item.shelf_code) or item.pk}.pdf",
    )


@staff_required
def storage_labels(request: HttpRequest) -> HttpResponse:
    """Labels for several items at once: ``?ids=3,5,8`` (the item list sends
    the in-storage rows of the page being viewed). Unknown or malformed ids
    are skipped; the printout follows shelf order."""
    ids = [
        int(part) for part in (request.GET.get("ids") or "").split(",")
        if part.strip().isdigit()
    ][:MAX_LABELS_PER_PRINT]
    items = (
        StoredItem.objects.filter(pk__in=ids)
        .select_related("category")
        .order_by("shelf_code")
    )
    return _labels_response(
        request, items, back_url=reverse("storage_item_list"), filename="labels.pdf"
    )


# ---------------------------------------------------------------------------
# Bonus 2 — public read-only found-items page (no login)
# ---------------------------------------------------------------------------

PUBLIC_PAGE_SIZE = 24


def public_found_items(request: HttpRequest) -> HttpResponse:
    """What the office is holding right now, for anyone on campus.

    Privacy by omission: only the title, category, colour and the day the
    item reached the office are shown. Photos, descriptions, shelf codes,
    finder/owner identities and contact details never leave the staff UI
    (an ID card photo or a description would identify its owner, and the
    shelf code would help someone claim what is not theirs). The owner
    proves ownership through the Telegram bot, which the page links to.
    """
    lang = _ui_lang(request)
    query = (request.GET.get("q") or "").strip()[:80]
    category_id = request.GET.get("category") or ""

    items = (
        StoredItem.objects.filter(status="in_storage")
        .select_related("category", "color", "found_report")
        .order_by("-received_at")
    )
    if query:
        items = items.filter(
            Q(title__icontains=query)
            | Q(found_report__title_uz__icontains=query)
            | Q(found_report__title_ru__icontains=query)
            | Q(found_report__title_en__icontains=query)
        )
    selected_category = None
    if category_id.isdigit():
        selected_category = int(category_id)
        items = items.filter(category_id=selected_category)

    paginator = Paginator(items, PUBLIC_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))
    rows = [
        {
            "title": item.found_report.title_in(lang) if item.found_report else item.title,
            "category": item.category.localized_name(lang),
            "emoji": item.category.emoji,
            "color": item.color.localized_name(lang),
            "received": timezone.localtime(item.received_at).date(),
        }
        for item in page_obj
    ]
    filters = {key: value for key, value in (("q", query), ("category", category_id)) if value}
    return render(request, "public/found_items.html", {
        "rows": rows,
        "page_obj": page_obj,
        "total_count": paginator.count,
        "query": query,
        "selected_category": selected_category,
        "category_choices": _category_choices(lang),
        "filter_query": urlencode(filters),
        "bot_url": f"https://t.me/{settings.BOT_USERNAME}",
        "bot_username": settings.BOT_USERNAME,
    })
