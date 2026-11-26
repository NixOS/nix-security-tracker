from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from api.server_info import serializers


class ServerInfoView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(
        responses={200: serializers.ServerInfo},
        description="Returns public server information: deployment mode, git revision, and disclaimer flags.",
    )
    def get(self, request: Request) -> Response:
        data = {
            "debug": settings.DEBUG,
            "production": settings.PRODUCTION,
            "revision": settings.REVISION,
            "show_demo_disclaimer": settings.SHOW_DEMO_DISCLAIMER,
        }
        serializer = serializers.ServerInfo(data)
        return Response(serializer.data)
