from argparse import ArgumentParser
from typing import Any

from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.github.provider import GitHubProvider
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from shared.auth.dev_login import dev_login_url


class Command(BaseCommand):
    help = (
        "Create or update a user and print a single-use login link. "
        "For development without GitHub credentials; refused in production."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("username", nargs="?", default="dev")
        parser.add_argument(
            "--security-team",
            action="store_true",
            help="Add the user to the security team",
        )
        parser.add_argument(
            "--committer",
            action="store_true",
            help="Add the user to the Nixpkgs committers",
        )
        parser.add_argument(
            "--matching-training",
            action="store_true",
            help="Give the user access to matching training data",
        )
        parser.add_argument(
            "--superuser",
            action="store_true",
            help="Give the user access to the Django admin",
        )
        parser.add_argument(
            "--github-id",
            type=int,
            help="GitHub user ID, e.g. to act as a maintainer from ingested data "
            "(default: a negative ID that can't clash with a real one)",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if settings.PRODUCTION:
            raise CommandError("dev_login is not available in production")

        with transaction.atomic():
            user, _ = User.objects.get_or_create(username=options["username"])
            if not user.is_active:
                raise CommandError(f"{user.username} is inactive")
            groups = [
                name
                for flag, name in [
                    ("security_team", settings.DB_SECURITY_TEAM),
                    ("committer", settings.DB_COMMITTERS_TEAM),
                    ("matching_training", settings.DB_MATCHING_TRAINING_DATA_GROUP),
                ]
                if options[flag]
            ]
            for name in groups:
                user.groups.add(Group.objects.get_or_create(name=name)[0])
            if options["superuser"]:
                user.is_staff = user.is_superuser = True
                user.save(update_fields=["is_staff", "is_superuser"])

            # The application expects every user to have a GitHub account.
            social, _ = SocialAccount.objects.get_or_create(
                user=user,
                provider=GitHubProvider.id,
                defaults={
                    "uid": str(-user.pk),
                    "extra_data": {"login": user.username},
                },
            )
            if options["github_id"] is not None:
                social.uid = str(options["github_id"])
                social.save(update_fields=["uid"])

        self.stdout.write(dev_login_url(user))
