from rest_framework import serializers as drf


class CurrentUser(drf.Serializer):
    username = drf.CharField()
    avatar_url = drf.URLField(allow_null=True)
    is_admin = drf.BooleanField()
    is_committer = drf.BooleanField()
