from drf_spectacular.utils import extend_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from api.me import serializers


class CurrentUserView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: serializers.CurrentUser},
        description="Returns the currently authenticated user's information.",
    )
    def get(self, request: Request) -> Response:
        from shared.auth import isadmin, iscommitter

        user = request.user

        # Get GitHub avatar URL from social account if available
        avatar_url = None
        social_account = user.socialaccount_set.filter(provider="github").first()
        if social_account:
            avatar_url = social_account.extra_data.get("avatar_url")

        data = {
            "username": user.username,
            "avatar_url": avatar_url,
            "is_admin": isadmin(user),
            "is_committer": iscommitter(user),
        }

        serializer = serializers.CurrentUser(data)
        return Response(serializer.data)
