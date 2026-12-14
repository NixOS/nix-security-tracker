from rest_framework import serializers as drf


class ErrorDetail(drf.Serializer):
    """
    Standard error response body used across all API endpoints.
    Use this with @extend_schema responses to avoid 'No response body' in the generated schema.
    """

    detail = drf.CharField()
