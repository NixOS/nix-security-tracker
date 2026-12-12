from datetime import datetime
from typing import Any, cast

from django.core.exceptions import ValidationError
from django.db.models.query import QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_filters import rest_framework as filters
from django_filters.fields import IsoDateTimeField
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets
from rest_framework.mixins import ListModelMixin, RetrieveModelMixin
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response

from api.issues.serializers import IssueSerializer
from api.params import (
    ACTIVITY_LOG_PARAMETER,
    EXPAND_PARAMETER,
    activity_log_requested,
    parse_expand_fields,
)
from api.serializers import ErrorDetailSerializer
from api.suggestions.serializers import build_activity_log_map
from shared.models import (
    NIXPKGS_ISSUE_CODE_REGEX,
    NixpkgsIssue,
)


class IssuePagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 100


class AwareDateTimeField(IsoDateTimeField):
    default_error_messages = {
        "invalid": "Enter an ISO 8601 timestamp with a time zone (Z or an offset).",
    }

    def to_python(self, value: Any) -> datetime | None:
        if value in self.empty_values:
            return None
        try:
            parsed = parse_datetime(value)
        except ValueError:
            parsed = None
        if parsed is None or timezone.is_naive(parsed):
            raise ValidationError(self.error_messages["invalid"], code="invalid")
        return parsed


class AwareDateTimeFilter(filters.IsoDateTimeFilter):
    field_class = AwareDateTimeField


class IssueFilterSet(filters.FilterSet):
    state = filters.ChoiceFilter(
        choices=[("open", "open"), ("closed", "closed")],
        method="filter_state",
        label="Filter by state of the published GitHub issue and its closing pull requests",
    )
    changed_since = AwareDateTimeFilter(
        method="filter_changed_since",
        label="Filter by a change to the issue, the activity log of its suggestions or its GitHub issue and pull requests at or after a time (ISO 8601 with a time zone)",
    )

    class Meta:
        model = NixpkgsIssue
        fields = ["state", "changed_since"]

    def filter_state(
        self, queryset: QuerySet[NixpkgsIssue], name: str, value: str
    ) -> QuerySet[NixpkgsIssue]:
        return queryset.closed() if value == "closed" else queryset.open()

    def filter_changed_since(
        self, queryset: QuerySet[NixpkgsIssue], name: str, value: datetime
    ) -> QuerySet[NixpkgsIssue]:
        return queryset.changed_since(value)


class IssueViewSet(ListModelMixin, RetrieveModelMixin, viewsets.GenericViewSet):
    queryset = NixpkgsIssue.objects.all()
    serializer_class = IssueSerializer
    pagination_class = IssuePagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = IssueFilterSet
    permission_classes = [AllowAny]
    lookup_field = "code"
    lookup_value_regex = NIXPKGS_ISSUE_CODE_REGEX

    def get_queryset(self) -> QuerySet[NixpkgsIssue]:  # pyright: ignore[reportIncompatibleMethodOverride]
        return (
            NixpkgsIssue.objects.prefetch_related(
                "suggestions__cached",
                "suggestions__cve__container__references__tags",
                "github_items__events",
                "github_items__closed_by__pull_request__events",
            )
            # Newest issues first; the primary key breaks ties so pages are stable.
            .order_by("-created_at", "-pk")
            .distinct()
        )

    def get_serializer_context(self) -> dict:
        context = super().get_serializer_context()
        request = cast(Request, self.request)
        expand_suggestions = "suggestions" in parse_expand_fields(request)
        context["expand_suggestions"] = expand_suggestions
        # Only meaningful when suggestions are inlined; otherwise there is nothing
        # to attach the activity log to.
        context["include_activity_log"] = expand_suggestions and activity_log_requested(
            request
        )
        return context

    def _add_activity_log_context(
        self, issues: list[NixpkgsIssue], context: dict
    ) -> dict:
        """Batch the activity log for all suggestions embedded in the given issues."""
        if context.get("include_activity_log"):
            suggestion_ids = [
                suggestion.pk
                for issue in issues
                for suggestion in issue.suggestions.all()
            ]
            context["activity_logs"] = build_activity_log_map(suggestion_ids)
        return context

    @extend_schema(
        operation_id="listIssues",
        description=(
            "List all Nixpkgs security issues, sorted by most recently created first. "
            "With changed_since, list only the issues that were edited, got a new activity log entry on one of their suggestions, got a newly recorded GitHub event or gained or lost a closing pull request at or after the given time. "
            "The time is an ISO 8601 timestamp with a time zone, for example 2026-12-04T07:30:00Z. "
            "The modification time of a listed issue can be older than the given time. "
            "A change becomes visible when its transaction commits, which can be a moment after its recorded time. "
            "When polling, start each window a little before the previous one, by the server's clock. "
            "Deleted issues are not listed, so if you need to notice deletions, re-read the full range periodically. "
        ),
        parameters=[EXPAND_PARAMETER, ACTIVITY_LOG_PARAMETER],
        responses={200: IssueSerializer(many=True)},
    )
    def list(self, request: Request) -> Response:
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        issues = page if page is not None else list(queryset)
        context = self.get_serializer_context()
        if context["expand_suggestions"]:
            for issue in issues:
                for suggestion in issue.suggestions.all():
                    suggestion.ensure_fresh_cache()
        context = self._add_activity_log_context(issues, context)
        serializer = self.get_serializer_class()(issues, many=True, context=context)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @extend_schema(
        operation_id="getIssue",
        description=("Get full details of a Nixpkgs security issue. "),
        parameters=[EXPAND_PARAMETER, ACTIVITY_LOG_PARAMETER],
        responses={200: IssueSerializer, 404: ErrorDetailSerializer},
    )
    def retrieve(self, request: Request, code: str) -> Response:
        instance = self.get_object()
        context = self.get_serializer_context()
        if context["expand_suggestions"]:
            for suggestion in instance.suggestions.all():
                suggestion.ensure_fresh_cache()
        context = self._add_activity_log_context([instance], context)
        serializer = self.get_serializer_class()(instance, many=False, context=context)
        return Response(serializer.data)
