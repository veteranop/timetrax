from django.urls import path

from . import api_v1

urlpatterns = [
    path("", api_v1.index, name="api_v1_index"),
    path("openapi.json", api_v1.openapi, name="api_v1_openapi"),
    path("tickets/", api_v1.tickets, name="api_v1_tickets"),
    path("tickets/<int:pk>/", api_v1.ticket_detail, name="api_v1_ticket"),
    path("tickets/<int:pk>/comments/", api_v1.ticket_comments, name="api_v1_comments"),
    path("tickets/<int:pk>/worklog/", api_v1.ticket_worklog, name="api_v1_worklog"),
    path("clients/", api_v1.clients, name="api_v1_clients"),
    path("clients/<int:pk>/", api_v1.client_detail, name="api_v1_client"),
    path("patch-batches/", api_v1.patch_batches, name="api_v1_batches"),
    path("patch-batches/<int:pk>/", api_v1.patch_batch_detail, name="api_v1_batch"),
    path("patch-batches/<int:pk>/result/", api_v1.patch_batch_result, name="api_v1_batch_result"),
    path("patch-batches/<int:pk>/send/", api_v1.patch_batch_send, name="api_v1_batch_send"),
    path("reports/", api_v1.report_list, name="api_v1_reports"),
    path("reports/<slug:slug>/", api_v1.report_run, name="api_v1_report"),
]
