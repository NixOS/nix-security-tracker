"""
URL configuration for tracker project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from allauth.account.decorators import secure_admin_login
from django.conf import settings
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.generic import TemplateView

from shared.auth.dev_login import dev_login

# SPA catch-all: serves the same template for all paths (client-side routing)

# `ensure_csrf_cookie` guarantees a first-time anonymous visitor already has a CSRF cookie before they click "Login with GitHub" (POST).
# Otherwise the first login attempt fails with a CSRF 403.
spa_view = ensure_csrf_cookie(TemplateView.as_view(template_name="frontend.html"))

admin.site.login = secure_admin_login(admin.site.login)

urlpatterns = [
    path("", include("django_prometheus.urls")),
    path("", include("webview.urls")),
    path("api/", include("api.urls")),
    path("feeds/", include("feeds.urls")),
    path("admin/", admin.site.urls),
    path("accounts/", include("allauth.urls")),
    path("_allauth/", include("allauth.headless.urls")),
    re_path(r"^(?:.*)?$", spa_view, name="spa"),
]

if settings.DEBUG:
    urlpatterns.insert(-1, path("debug/", include("debug_toolbar.urls")))

if not settings.PRODUCTION:
    urlpatterns.insert(
        -1, path("dev/login/<uidb64>/<token>/", dev_login, name="dev_login")
    )
