from django.urls import path

from . import portal_views as v

urlpatterns = [
    path("", v.portal_home, name="portal_home"),
    path("login/", v.portal_login, name="portal_login"),
    path("login/code/", v.portal_code, name="portal_code"),
    path("logout/", v.portal_logout, name="portal_logout"),
    path("requests/", v.portal_requests, name="portal_requests"),
    path("requests/new/", v.portal_new_request, name="portal_new"),
    path("requests/<int:pk>/", v.portal_request_detail, name="portal_request"),
    path("approve/<str:token>/", v.portal_approve_link, name="portal_approve_link"),
    path("approvals/", v.portal_approvals, name="portal_approvals"),
    path("approvals/<int:pk>/", v.portal_approval_detail, name="portal_approval"),
    path("reports/", v.portal_reports, name="portal_reports"),
    path("reports/service/<int:year>/<int:month>/", v.portal_service_report, name="portal_service_report"),
    path("reports/hours/", v.portal_hours_report, name="portal_hours_report"),
    path("reports/<slug:slug>/", v.portal_canned_report, name="portal_canned"),
]
