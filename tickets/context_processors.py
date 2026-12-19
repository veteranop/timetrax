from .models import SiteSettings


def site(request):
    """Expose the admin-edited site settings to every template as `site`."""
    return {"site": SiteSettings.load()}
