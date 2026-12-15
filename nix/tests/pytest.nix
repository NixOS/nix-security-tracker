{
  lib,
  runCommand,
  package,
  django-env,
  database-url,
}:
let
  python = package.pythonModule.withPackages (_: [ package ] ++ package.passthru.nativeCheckInputs);
in
lib.genAttrs
  [
    "shared"
    "api"
    "webview"
    "feeds"
  ]
  (
    module-name:
    runCommand "nix-security-tracker-tests-${module-name}"
      (
        django-env {
          inherit database-url;
          overrides = {
            LOCAL_NIXPKGS_CHECKOUT = "nixpkgs";
            METRICS_TEXTFILE_DIR = "metrics";
            EVALUATION_LOGS_DIRECTORY = "evaluation-logs";
          };
        }
        // {
          nativeBuildInputs = [ python ] ++ package.passthru.nativeCheckInputs;
        }
      )
      ''
        mkdir nixpkgs metrics
        pytest -c ${package.src}/pyproject.toml --rootdir . -p no:cacheprovider --pyargs ${module-name} -v
        touch $out
      ''
  )
