{ config, ... }:
{
  imports = [ ./tracker.nix ];

  networking.hostName = "sectracker-staging";

  custom.dump-db.authorizedKeyFiles = with config.custom.keys; [
    florentc
    DarshanCode2005
  ];

  services.nix-security-tracker = {
    enable = true;
    production = true;
    domain = "tracker-staging.security.nixos.org";

    settings = {
      SHOW_DEMO_DISCLAIMER = true;
      GH_ISSUES_PING_MAINTAINERS = false;
      GH_ORGANIZATION = "Nix-Security-WG";
      GH_ISSUES_REPO = "sectracker-testing";
      GH_SECURITY_TEAM = "sectracker-testing-security";
      GH_COMMITTERS_TEAM = "sectracker-testing-committers";
      EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend";
    };

    secrets = {
      SECRET_KEY = config.age.secrets.django-secret-key.path;
      GH_CLIENT_ID = config.age.secrets.gh-client.path;
      GH_SECRET = config.age.secrets.gh-secret.path;
      GH_WEBHOOK_SECRET = config.age.secrets.gh-webhook-secret.path;
      GH_APP_PRIVATE_KEY = config.age.secrets.gh-app-private-key.path;
      GH_APP_INSTALLATION_ID = config.age.secrets.gh-app-installation-id.path;
    };
    maxJobProcessors = 1;
  };

  age.secrets = {
    django-secret-key.file = ../secrets/staging-django-secret-key.age;
    gh-client.file = ../secrets/staging-gh-client.age;
    gh-secret.file = ../secrets/staging-gh-secret.age;
    gh-webhook-secret.file = ../secrets/staging-gh-webhook-secret.age;
    gh-app-private-key.file = ../secrets/staging-nixpkgs-security-tracker.2024-12-09.private-key.pem.age;
    gh-app-installation-id.file = ../secrets/staging-gh-app-installation-id.age;
  };
}
