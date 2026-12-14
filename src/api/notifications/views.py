from typing import Any, cast

from django.db.models import QuerySet
from drf_spectacular.utils import extend_schema
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.mixins import DestroyModelMixin, ListModelMixin, RetrieveModelMixin
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

import api.serializers
from api.notifications import serializers
from api.params import (
    ACTIVITY_LOG_PARAMETER,
    EXPAND_PARAMETER,
    activity_log_requested,
    parse_expand_fields,
)
from api.suggestions.serializers import build_activity_log_map
from webview.models import Notification, SuggestionNotification


class NotificationPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "per_page"
    max_page_size = 100

    def get_paginated_response(self, data: list) -> Response:
        response = super().get_paginated_response(data)
        request = cast(Request, self.request)
        response_data = cast(dict, response.data)
        response_data["unread_count"] = request.user.profile.unread_notifications_count
        return response

    def get_paginated_response_schema(self, schema: dict) -> dict:
        response_schema = cast(dict, super().get_paginated_response_schema(schema))
        response_schema["properties"]["unread_count"] = {
            "type": "integer",
            "example": 3,
        }
        response_schema["required"].append("unread_count")
        return response_schema


class NotificationViewSet(
    ListModelMixin,
    RetrieveModelMixin,
    DestroyModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [IsAuthenticated]
    serializer_class = serializers.Notification
    pagination_class = NotificationPagination

    def get_queryset(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
    ) -> QuerySet[Notification]:
        return (
            Notification.objects.filter(user=self.request.user)
            .select_related(
                "suggestionnotification__suggestion__cve",
                "suggestionnotification__suggestion__cached",
            )
            .prefetch_related(
                "suggestionnotification__suggestion__cve__container__references__tags",
            )
            .select_subclasses()
            .order_by("-created_at")
        )

    def get_serializer_context(self) -> dict:
        context = super().get_serializer_context()
        request = cast(Request, self.request)
        expand_suggestion = "suggestion" in parse_expand_fields(request)
        context["expand_suggestion"] = expand_suggestion
        # Only meaningful when the suggestion is inlined; otherwise there is
        # nothing to attach the activity log to.
        context["include_activity_log"] = expand_suggestion and activity_log_requested(
            request
        )
        return context

    def _add_activity_log_context(
        self, notifications: list[Notification], context: dict
    ) -> dict:
        """Batch the activity log for all suggestions embedded in the given notifications."""
        if context.get("include_activity_log"):
            suggestion_ids = [
                notif.suggestion_id
                for notif in notifications
                if isinstance(notif, SuggestionNotification)
            ]
            context["activity_logs"] = build_activity_log_map(suggestion_ids)
        return context

    @extend_schema(
        operation_id="listNotifications",
        description=(
            "List notifications for the authenticated user, ordered by most recent. "
            "Supports `expand=suggestion` to inline the full suggestion object on suggestion "
            "notifications instead of just its id."
        ),
        parameters=[EXPAND_PARAMETER, ACTIVITY_LOG_PARAMETER],
        responses={200: serializers.Notification},
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        notifications = page if page is not None else list(queryset)
        context = self._add_activity_log_context(
            notifications, self.get_serializer_context()
        )
        serializer = self.get_serializer_class()(
            notifications, many=True, context=context
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @extend_schema(
        operation_id="getNotification",
        description=(
            "Get full details of a single notification. "
            "Supports `expand=suggestion` to inline the full suggestion object on suggestion "
            "notifications instead of just its id."
        ),
        parameters=[EXPAND_PARAMETER, ACTIVITY_LOG_PARAMETER],
        responses={200: serializers.Notification, 404: api.serializers.ErrorDetail},
    )
    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        context = self._add_activity_log_context(
            [instance], self.get_serializer_context()
        )
        serializer = self.get_serializer_class()(instance, context=context)
        return Response(serializer.data)

    @extend_schema(
        operation_id="updateNotification",
        description="Mark a single notification as read or unread.",
        request=serializers.NotificationUpdate,
        responses={
            200: serializers.Notification,
            400: api.serializers.ErrorDetail,
            404: api.serializers.ErrorDetail,
        },
    )
    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        update_serializer = serializers.NotificationUpdate(data=request.data)
        update_serializer.is_valid(raise_exception=True)
        instance.mark_read(update_serializer.validated_data["is_read"])
        context = self.get_serializer_context()
        return Response(serializers.Notification(instance, context=context).data)

    @extend_schema(
        operation_id="deleteNotification",
        description="Delete a single notification.",
        responses={204: None, 404: api.serializers.ErrorDetail},
    )
    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return super().destroy(request, *args, **kwargs)

    @extend_schema(
        operation_id="markAllNotificationsRead",
        description="Mark all of the authenticated user's notifications as read.",
        request=None,
        responses={200: serializers.NotificationUnreadCount},
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="mark-all-read",
        serializer_class=serializers.NotificationUnreadCount,
    )
    def mark_all_read(self, request: Request) -> Response:
        request.user.profile.mark_all_read_for_user()
        return Response({"unread_count": 0})

    @extend_schema(
        operation_id="clearReadNotifications",
        description="Delete all of the authenticated user's read notifications.",
        responses={200: serializers.NotificationDeletedCount},
    )
    @action(
        detail=False,
        methods=["delete"],
        url_path="clear-read",
        serializer_class=serializers.NotificationDeletedCount,
    )
    def clear_read(self, request: Request) -> Response:
        deleted_count = request.user.profile.clear_read_for_user()
        return Response({"deleted_count": deleted_count})

    @extend_schema(
        operation_id="getNotificationsUnreadCount",
        description=(
            "Get the authenticated user's unread notification count. "
            "Lightweight endpoint intended for badges/indicators shown outside the "
            "notification center itself (e.g. a header bell), so it doesn't require "
            "fetching a full notification page."
        ),
        responses={200: serializers.NotificationUnreadCount},
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="unread-count",
        serializer_class=serializers.NotificationUnreadCount,
    )
    def unread_count(self, request: Request) -> Response:
        return Response(
            {"unread_count": request.user.profile.unread_notifications_count}
        )
