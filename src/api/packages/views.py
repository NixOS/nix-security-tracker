from typing import Any

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from api.packages.serializers import (
    PackageExistsSerializer,
    PackageMergeSerializer,
    PackageSearchQuerySerializer,
    PackageSearchResponseSerializer,
    PackageSerializer,
    PackageSplitSerializer,
)
from api.suggestions.views import CanEditSuggestion
from api.throttling import SearchRateThrottle
from shared.models.nix_evaluation import NixDerivation
from shared.models.package import Package
from shared.package_clustering import (
    PackageCorrectionConflictError,
    fuzzy_search_packages,
    merge_packages,
    prefix_search_packages,
    split_package,
)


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
    """Public endpoint to search packages by attribute path or name."""

    permission_classes = [AllowAny]
    throttle_classes = [SearchRateThrottle]

    @extend_schema(
        operation_id="searchPackages",
        description=(
            "Search packages by attribute path or package name: prefix matches first, then fuzzy matches. "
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
        query, limit = validated["q"], validated["limit"]
        prefix_matches = prefix_search_packages(query, limit)
        # Fuzzy search scores every match before ranking, so skip it when prefix matches fill `limit`.
        fuzzy_matches = (
            fuzzy_search_packages(query, limit) if len(prefix_matches) < limit else []
        )
        serializer = PackageSearchResponseSerializer.from_matches(
            prefix_matches, fuzzy_matches, limit
        )
        return Response(serializer.data)


def _conflict(error: PackageCorrectionConflictError) -> Response:
    return Response({"detail": str(error)}, status=status.HTTP_409_CONFLICT)


_CORRECTION_ERRORS = {
    400: OpenApiResponse(description="Invalid input"),
    404: OpenApiResponse(description="Package not found"),
    409: OpenApiResponse(
        description="A concurrent clustering or garbage collection job holds or changed the packages"
    ),
}


class PackageSplitView(APIView):
    """Split attributes off a package into a new package."""

    permission_classes = [IsAuthenticated, CanEditSuggestion]

    @extend_schema(
        operation_id="splitPackage",
        description="Move some attributes of a package, with their derivations, to a new package.",
        request=PackageSplitSerializer,
        responses={201: PackageSerializer, **_CORRECTION_ERRORS},
    )
    def post(self, request: Request) -> Response:
        params = PackageSplitSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        validated: dict[str, Any] = params.validated_data  # type: ignore[assignment]
        package = get_object_or_404(Package, pk=validated["package_id"])
        try:
            new = split_package(package, validated["attrpaths"])
        except PackageCorrectionConflictError as error:
            return _conflict(error)
        except Package.DoesNotExist as error:
            return Response({"detail": str(error)}, status=status.HTTP_404_NOT_FOUND)
        return Response(PackageSerializer(new).data, status=status.HTTP_201_CREATED)


class PackageMergeView(APIView):
    """Merge one package into another."""

    permission_classes = [IsAuthenticated, CanEditSuggestion]

    @extend_schema(
        operation_id="mergePackages",
        description="Move all attributes and derivations of the source package to the target package, and delete the source.",
        request=PackageMergeSerializer,
        responses={200: PackageSerializer, **_CORRECTION_ERRORS},
    )
    def post(self, request: Request) -> Response:
        params = PackageMergeSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        validated: dict[str, Any] = params.validated_data  # type: ignore[assignment]
        target = get_object_or_404(Package, pk=validated["target_package_id"])
        source = get_object_or_404(Package, pk=validated["source_package_id"])
        try:
            merged = merge_packages(target, source)
        except PackageCorrectionConflictError as error:
            return _conflict(error)
        except Package.DoesNotExist as error:
            # Deleted concurrently, after the lookup above.
            return Response({"detail": str(error)}, status=status.HTTP_404_NOT_FOUND)
        return Response(PackageSerializer(merged).data)
