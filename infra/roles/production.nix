{ config, ... }:
{
  imports = [ ./tracker.nix ];

  networking.hostName = "sectracker";

  services.nix-security-tracker = {
    enable = true;
    production = true;
    domain = "tracker.security.nixos.org";

    settings = {
      GH_ISSUES_PING_MAINTAINERS = true;
      GH_ORGANIZATION = "nixos";
      GH_ISSUES_REPO = "nixpkgs";
      GH_SECURITY_TEAM = "security";
      GH_COMMITTERS_TEAM = "nixpkgs-committers";
      GH_ISSUES_LABELS = [ "1.severity: security" ];
      EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend";
      EMAIL_HOST = "umbriel.nixos.org";
      EMAIL_PORT = 465;
      EMAIL_USE_SSL = true;
      EMAIL_HOST_USER = "noreply-securitytracker@nixos.org";
      DEFAULT_FROM_EMAIL = "noreply-securitytracker@nixos.org";
    };

    secrets = {
      SECRET_KEY = config.age.secrets.django-secret-key.path;
      GH_CLIENT_ID = config.age.secrets.gh-client.path;
      GH_SECRET = config.age.secrets.gh-secret.path;
      GH_WEBHOOK_SECRET = config.age.secrets.gh-webhook-secret.path;
      GH_APP_PRIVATE_KEY = config.age.secrets.gh-app-private-key.path;
      GH_APP_INSTALLATION_ID = config.age.secrets.gh-app-installation-id.path;
      EMAIL_HOST_PASSWORD = config.age.secrets.email-host-password.path;
      ADMINS = config.age.secrets.admins.path;
    };
    maxJobProcessors = 1;
  };

  age.secrets = {
    django-secret-key.file = ../secrets/django-secret-key.age;
    gh-client.file = ../secrets/gh-client.age;
    gh-secret.file = ../secrets/gh-secret.age;
    gh-webhook-secret.file = ../secrets/gh-webhook-secret.age;
    gh-app-private-key.file = ../secrets/nixpkgs-security-tracker.private-key.pem.age;
    gh-app-installation-id.file = ../secrets/gh-app-installation-id.age;
    email-host-password.file = ../secrets/email-host-password.age;
    admins.file = ../secrets/admins.age;
  };
}
