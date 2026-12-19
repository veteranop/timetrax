from django.urls import path

from . import views

app_name = "tickets"

urlpatterns = [
    path("", views.ticket_list, name="list"),
    path("ticket/new/", views.ticket_create, name="create"),
    path("ticket/<int:pk>/", views.ticket_detail, name="detail"),
    path("worknote/<int:pk>/edit/", views.worknote_edit, name="worknote_edit"),
    path("comment/<int:pk>/edit/", views.comment_edit, name="comment_edit"),
    path("billing/", views.billing_dashboard, name="billing"),
    path("billing/invoice/", views.create_invoice, name="create_invoice"),
    path("billing/sync-clients/", views.sync_clients, name="sync_clients"),
    path("reports/", views.reports_view, name="reports"),
    path("reports/canned/<slug:slug>/", views.canned_report_view, name="canned_report"),
    path("reports/service/", views.client_report_view, name="client_report"),
    path("reports/export.csv", views.reports_export, name="reports_export"),
    path("settings/", views.settings_view, name="settings"),
    path("preview/portal/", views.preview_portal, name="preview_portal"),
    path("preview/approval/", views.preview_approval, name="preview_approval"),
]
