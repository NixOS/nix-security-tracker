from typing import Any

from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from api.packages.serializers import (
    PackageExistsSerializer,
    PackageSearchQuerySerializer,
    PackageSearchResponseSerializer,
)
from api.throttling import SearchRateThrottle
from shared.models.nix_evaluation import NixDerivation
from shared.package_clustering import search_packages


class PackageExistsView(APIView):
    """Public endpoint to check whether a package attribute name exists."""

    permission_classes = [AllowAny]

    @extend_schema(
        operation_id="getPackageExists",
        description="Check whether a package with the given attribute name currently exists in Nixpkgs.",
        responses={200: PackageExistsSerializer},
    )
    def get(self, request: Request, package_name: str) -> Response:
        # FIXME(@florentc): For now the concept of package here still relies on attribute names.
        # This needs to be refactored to rely on the package data model when we wire it the the users globally.
        exists = NixDerivation.objects.filter(attribute=package_name).exists()
        serializer = PackageExistsSerializer({"exists": exists})
        return Response(serializer.data)


class PackageSearchView(APIView):
    """Public endpoint to fuzzy-search packages by attribute path or name."""

    permission_classes = [AllowAny]
    throttle_classes = [SearchRateThrottle]

    @extend_schema(
        operation_id="searchPackages",
        description=(
            "Fuzzy-search packages by attribute path or package name. "
            "Returns matching attributes keyed by attribute path, and the package groups "
            "they belong to, both ordered by best match."
        ),
        parameters=[
            OpenApiParameter("q", str, required=True),
            OpenApiParameter("limit", int, required=False),
        ],
        responses={200: PackageSearchResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        params = PackageSearchQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        validated: dict[str, Any] = params.validated_data  # type: ignore[assignment]
        packages = search_packages(validated["q"], validated["limit"])
        serializer = PackageSearchResponseSerializer.from_packages(packages)
        return Response(serializer.data)
