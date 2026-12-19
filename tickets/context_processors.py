from .models import PatchBatch, SiteSettings


def site(request):
    """Expose the admin-edited site settings to every template as `site`, plus the number of
    patch batches waiting on a client (staff navigation badge)."""
    ctx = {"site": SiteSettings.load()}
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated and getattr(user, "is_operator", False) \
            and not getattr(request, "is_portal", False):
        ctx["pending_approvals"] = PatchBatch.objects.filter(status=PatchBatch.Status.PENDING).count()
    return ctx
