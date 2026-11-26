from rest_framework import serializers as drf


class TokenInfo(drf.Serializer):
    created = drf.DateTimeField()
    expiry = drf.DateTimeField()
    ttl_days = drf.IntegerField(
        help_text="Number of days the token lifetime is extended by when using the extend endpoint."
    )


class NewToken(drf.Serializer):
    created = drf.DateTimeField()
    expiry = drf.DateTimeField()
    token = drf.CharField(
        help_text="Raw token value. Shown once — store it immediately."
    )
    ttl_days = drf.IntegerField(
        help_text="Number of days the token lifetime is extended by when using the extend endpoint."
    )
