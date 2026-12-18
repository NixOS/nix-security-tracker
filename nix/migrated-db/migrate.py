"""Apply every migration to an empty database."""

import django
from django.core.management import call_command
from django.db.models.signals import post_migrate

django.setup()
# Content types and permissions come from the installed applications, which are stand-ins here.
# The `migrate` that runs after restoring the dump creates them from the real ones.
post_migrate.receivers.clear()
call_command("migrate", skip_checks=True)
