from rest_framework import serializers as drf


class ServerInfo(drf.Serializer):
    debug = drf.BooleanField(
        help_text="Whether Django DEBUG mode is active (indicates a testing environment)"
    )
    production = drf.BooleanField(help_text="Whether this is a production deployment")
    revision = drf.CharField(
        help_text="Git revision (commit SHA) of the running server"
    )
    show_demo_disclaimer = drf.BooleanField(
        help_text="Whether to show the demo disclaimer (production deployment not yet stable)"
    )
