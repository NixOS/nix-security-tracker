from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework import routers

from api.issues.views import IssueViewSet
from api.matching.views import MatchingTrainingDataView
from api.me import CurrentUserView
from api.missing_cpes import MissingCPEsView
from api.notifications.views import NotificationViewSet
from api.packages.views import (
    PackageExistsView,
    PackageMergeView,
    PackageSearchView,
    PackageSplitView,
)
from api.server_info import ServerInfoView
from api.subscriptions.views import SubscriptionsViewSet
from api.suggestions.views import SuggestionViewSet
from api.tokens.views import TokenManagementView

v1_router = routers.DefaultRouter(trailing_slash=False)
v1_router.register(r"issues", IssueViewSet)
v1_router.register(r"notifications", NotificationViewSet, basename="notifications")
v1_router.register("suggestions", SuggestionViewSet)
v1_router.register("subscriptions", SubscriptionsViewSet)

urlpatterns = [
    path("v1/", include(v1_router.urls)),
    path("v1/me", CurrentUserView.as_view(), name="current-user"),
    path("v1/server-info", ServerInfoView.as_view(), name="server-info"),
    path("v1/packages/search", PackageSearchView.as_view(), name="package-search"),
    path("v1/packages/split", PackageSplitView.as_view(), name="package-split"),
    path("v1/packages/merge", PackageMergeView.as_view(), name="package-merge"),
    path(
        "v1/packages/<path:package_name>/exists",
        PackageExistsView.as_view(),
        name="package-exists",
    ),
    path("v1/tokens/me", TokenManagementView.as_view(), name="token-management"),
    path(
        "v1/matching-training-data",
        MatchingTrainingDataView.as_view(),
        name="matching-training-data",
    ),
    path("v1/missing-cpes", MissingCPEsView.as_view(), name="missing-cpes"),
    path("schema/", SpectacularAPIView.as_view(), name="schema"),
    path("docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
]
