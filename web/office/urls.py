"""URLs for the office staff web interface (Milestone 5)."""
from django.urls import path

from office import views

urlpatterns = [
    # Accounts
    path("accounts/login/", views.login_page, name="login_page"),
    path("accounts/logout/", views.logout_view, name="logout_page"),
    path("lang/<str:code>/", views.switch_language, name="switch_language"),

    # Public read-only page (bonus 2): no login
    path("found/", views.public_found_items, name="public_found_items"),

    # Main dashboard (requirement 2 of the M5 web UI brief)
    path("", views.dashboard_page, name="dashboard"),

    # Storage
    path("storage/", views.storage_item_list, name="storage_item_list"),
    path("storage/receive/", views.storage_receive, name="storage_receive"),
    path("storage/receive/prefill/<int:report_id>/", views.storage_receive_prefill, name="storage_receive_prefill"),
    path("storage/shelf-check/", views.storage_shelf_check, name="storage_shelf_check"),
    path("storage/export/", views.storage_export_csv, name="storage_export_csv"),
    path("storage/items/<int:item_id>/", views.storage_item_detail, name="storage_item_detail"),
    path("storage/items/<int:item_id>/handover/", views.storage_handover, name="storage_handover"),
    path("storage/items/<int:item_id>/label/", views.storage_item_label, name="storage_item_label"),
    path("storage/labels/", views.storage_labels, name="storage_labels"),
    path("reports/photo/<str:kind>/<int:report_id>/", views.report_photo, name="report_photo"),
    path("media/<path:file_path>", views.media_file, name="media_file"),

    # Reports
    path("reports/lost/", views.reports_lost_list, name="reports_lost_list"),
    path("reports/found/", views.reports_found_list, name="reports_found_list"),
    path("reports/lost/<int:report_id>/", views.reports_lost_detail, name="reports_lost_detail"),
    path("reports/matches/", views.reports_match_review, name="reports_match_review"),

    # Telegram users (read-only directory)
    path("users/", views.users_list, name="users_list"),

    # Catalog
    path("catalog/locations/", views.catalog_location_form, name="catalog_location_form"),
    path("catalog/locations/<int:location_id>/", views.catalog_location_form, name="catalog_location_edit"),
    path("catalog/categories/", views.catalog_category_form, name="catalog_category_form"),
    path("catalog/categories/<int:category_id>/", views.catalog_category_form, name="catalog_category_edit"),
]
