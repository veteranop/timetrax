"""URL configuration for config project."""
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path, reverse_lazy

from tickets.forms import PasswordResetRequestForm

urlpatterns = [
    path("admin/", admin.site.urls),
    path("login/", auth_views.LoginView.as_view(template_name="tickets/login.html"), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    # Password recovery — "Forgot password?" on the sign-in page. Reset links are
    # single-use and valid for PASSWORD_RESET_TIMEOUT (24h).
    path("password-reset/", auth_views.PasswordResetView.as_view(
        template_name="tickets/password_reset_form.html",
        email_template_name="tickets/password_reset_email.html",
        subject_template_name="tickets/password_reset_subject.txt",
        form_class=PasswordResetRequestForm,
    ), name="password_reset"),
    path("password-reset/done/", auth_views.PasswordResetDoneView.as_view(
        template_name="tickets/password_reset_done.html",
    ), name="password_reset_done"),
    path("reset/<uidb64>/<token>/", auth_views.PasswordResetConfirmView.as_view(
        template_name="tickets/password_reset_confirm.html",
        success_url=reverse_lazy("password_reset_complete"),
    ), name="password_reset_confirm"),
    path("reset/done/", auth_views.PasswordResetCompleteView.as_view(
        template_name="tickets/password_reset_complete.html",
    ), name="password_reset_complete"),
    # Client portal (public at PORTAL_HOSTS; see tickets/portal_guard.py)
    path("portal/", include("tickets.portal_urls")),
    path("", include("tickets.urls")),
    # REST API, version 1 (documented in docs/API.md and /api/v1/openapi.json)
    path("api/v1/", include("tickets.api_v1_urls")),
    # Legacy API, kept so existing n8n/Hermes integrations keep working. Deprecated.
    path("api/", include("tickets.api_urls")),
]
