from rest_framework import serializers as drf


class AutoSubscribe(drf.Serializer):
    enabled = drf.BooleanField()


class EmailNotifications(drf.Serializer):
    enabled = drf.BooleanField()


class PackageSubscriptions(drf.Serializer):
    packages = drf.ListField(
        child=drf.CharField(),
        help_text="Package attribute names the user has manually subscribed to",
    )


class PackageSubscriptionStatus(drf.Serializer):
    subscribed = drf.BooleanField(
        help_text="Whether the authenticated user is subscribed to this package",
    )


class AddPackageSubscription(drf.Serializer):
    package_name = drf.CharField(
        help_text="Nixpkgs attribute name of the package to subscribe to (e.g. 'firefox', 'python311Packages.requests')",
    )
