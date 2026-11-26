from enum import StrEnum
from typing import Any, cast

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers as drf

import api.suggestions.serializers
from shared.cache_suggestions import CachedSuggestion
from webview import models


class NotificationType(StrEnum):
    TEXT = "text"
    SUGGESTION = "suggestion"


class Notification(drf.ModelSerializer):
    is_obsolete = drf.SerializerMethodField()
    message = drf.SerializerMethodField()
    matching_maintained_packages = drf.SerializerMethodField()
    matching_subscribed_packages = drf.SerializerMethodField()
    suggestion_id = drf.SerializerMethodField()
    suggestion = drf.SerializerMethodField()
    title = drf.SerializerMethodField()
    type = drf.SerializerMethodField()

    class Meta:
        model = models.Notification
        fields = [
            "created_at",
            "id",
            "is_obsolete",
            "is_read",
            "message",
            "matching_maintained_packages",
            "matching_subscribed_packages",
            "suggestion_id",
            "suggestion",
            "title",
            "type",
        ]

    def _cached_suggestion(
        self, notif: models.SuggestionNotification
    ) -> CachedSuggestion:
        cached = getattr(notif, "_cached_suggestion", None)
        if cached is None:
            notif.suggestion.ensure_fresh_cache()
            cached = CachedSuggestion.model_validate(notif.suggestion.cached.payload)
            notif._cached_suggestion = cached  # type: ignore[attr-defined]
        return cached

    def get_is_obsolete(self, notif: models.Notification) -> bool:
        if isinstance(notif, models.TextNotification):
            return False
        return not (
            self.get_matching_maintained_packages(notif)
            or self.get_matching_subscribed_packages(notif)
        )

    def get_message(self, notif: models.Notification) -> str | None:
        if isinstance(notif, models.TextNotification):
            return notif.message
        return None

    @extend_schema_field(
        drf.DictField(child=api.suggestions.serializers.SuggestionPackage())
    )
    def get_matching_maintained_packages(
        self, notif: models.Notification
    ) -> dict[str, Any] | None:
        username = self.context["request"].user.username
        if isinstance(notif, models.SuggestionNotification):
            cached = self._cached_suggestion(notif)
            return {
                pname: api.suggestions.serializers.SuggestionPackage(entry.package).data
                for pname, entry in cached.packages.items()
                if entry.status == CachedSuggestion.PackageStatus.ACTIVE
                and any(
                    cached.maintainers[github_id].maintainer.github == username
                    for github_id in entry.package.maintainer_ids
                )
            }
        return None

    @extend_schema_field(
        drf.DictField(child=api.suggestions.serializers.SuggestionPackage())
    )
    def get_matching_subscribed_packages(
        self, notif: models.Notification
    ) -> dict[str, Any] | None:
        if isinstance(notif, models.SuggestionNotification):
            cached = self._cached_suggestion(notif)
            subscribed_attrs = set(
                self.context["request"].user.profile.package_subscriptions
            )
            return {
                attr: api.suggestions.serializers.SuggestionPackage(entry.package).data
                for attr, entry in cached.packages.items()
                if entry.status == CachedSuggestion.PackageStatus.ACTIVE
                and attr in subscribed_attrs
            }
        return None

    def get_suggestion_id(self, notif: models.Notification) -> int | None:
        if isinstance(notif, models.SuggestionNotification):
            return notif.suggestion_id
        return None

    @extend_schema_field(
        {
            "nullable": True,
            "allOf": [{"$ref": "#/components/schemas/Suggestion"}],
        }
    )
    def get_suggestion(self, notif: models.Notification) -> dict[str, Any] | None:
        """Embedded suggestions when notification is about a suggestion and `expand=suggestion` is passed"""
        if not self.context.get("expand_suggestion"):
            return None
        if isinstance(notif, models.SuggestionNotification):
            notif.suggestion.ensure_fresh_cache()
            return cast(
                dict[str, Any],
                api.suggestions.serializers.Suggestion(
                    notif.suggestion, context=self.context
                ).data,
            )
        return None

    def get_title(self, notif: models.Notification) -> str:
        return notif.title

    def get_type(self, notif: models.Notification) -> NotificationType:
        if isinstance(notif, models.TextNotification):
            return NotificationType.TEXT
        return NotificationType.SUGGESTION


class NotificationUpdate(drf.Serializer):
    """Request body for marking a notification read/unread."""

    is_read = drf.BooleanField(
        help_text="New read status for the notification.",
    )


class NotificationUnreadCount(drf.Serializer):
    """Response body carrying the authenticated user's unread notification count."""

    unread_count = drf.IntegerField(
        help_text="Number of unread notifications for the authenticated user.",
    )


class NotificationDeletedCount(drf.Serializer):
    """Response body carrying the number of notifications deleted by a bulk action."""

    deleted_count = drf.IntegerField(
        help_text="Number of read notifications that were deleted.",
    )
