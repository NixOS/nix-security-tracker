{
  system ? builtins.currentSystem,
  sources ? import ./npins,
  overlay ? import ./nix/overlay.nix,
  pkgs ? import sources.nixpkgs {
    config = { };
    overlays = [ overlay ];
    inherit system;
  },
}:
rec {
  inherit pkgs;

  # For exports.
  overlays = [ overlay ];
  frontend = pkgs.nix-security-tracker-frontend;
  package = pkgs.nix-security-tracker;
  module = import ./nix/configuration.nix;
  # Writeback caching on shared directories makes the guest miss edits from the host.
  # FIXME(@fricklerhandwerk): Remove once Nixpkgs allows disabling writeback separately.
  # See https://github.com/NixOS/nixpkgs/pull/573600
  nixpkgs-patched = pkgs.applyPatches {
    name = "nixpkgs-patched";
    src = sources.nixpkgs;
    patches = [ ./nix/nixpkgs-virtiofs-writeback.patch ];
  };
  vm-runner = pkgs.callPackage ./nix/vm-runner.nix {
    inherit
      (import nixpkgs-patched {
        config = { };
        inherit overlays system;
      })
      nixos
      ;
    nixos-module = {
      imports = [
        { _module.args.sources = sources; }
        ./nix/vm.nix
      ]
      ++ pkgs.lib.optional (builtins.pathExists ./.local) (
        pkgs.lib.warn "using configuration extension from ${toString ./.local}" ./.local
      );
    };
  };
  vm = pkgs.writeShellApplication {
    name = "vm";
    text = ''
      credentials=${pkgs.lib.escapeShellArg (toString ./.credentials)}
      mkdir -p "$credentials"
      (
        cd "$credentials"
        set +e -o noclobber
        echo foo > SECRET_KEY
        echo bar > GH_CLIENT_ID
        echo baz > GH_SECRET
        echo qux > GH_WEBHOOK_SECRET
        echo 123 > GH_APP_INSTALLATION_ID
        echo foo > GH_APP_PRIVATE_KEY
      ) 2>/dev/null || true
      runner=$(nix-build "${toString ./.}" -A vm-runner --no-out-link)
      exec "$runner/bin/run-vm"
    '';
  };

  git-hooks = pkgs.pre-commit-hooks {
    src =
      with pkgs.lib.fileset;
      toSource {
        root = ./.;
        fileset = gitTracked ./.;
      };
    imports = [ ./nix/git-hooks.nix ];
  };

  format = pkgs.writeShellApplication {
    name = "format";
    runtimeInputs = git-hooks.enabledPackages ++ [ git-hooks.config.package ];
    text = ''
      pre-commit run --all-files --hook-stage manual
    '';
  };

  # NixOS systems for deployment, see infra/deploy.sh
  staging = nixos ./infra/staging.nix;
  production = nixos ./infra/production.nix;
  # The dedicated host, its guests, and the scripts that install the guests from the host
  dedicated =
    let
      guests = builtins.mapAttrs (_: nixos) {
        production = ./infra/dedicated/guests/production.nix;
        staging = ./infra/dedicated/guests/staging.nix;
        support = ./infra/dedicated/guests/support.nix;
      };
    in
    guests
    // {
      host = nixos ./infra/dedicated;
      install = builtins.mapAttrs (
        name: system: pkgs.callPackage ./infra/dedicated/install.nix { inherit name system; }
      ) guests;
    };
  nixos =
    configuration:
    import (pkgs.path + "/nixos/lib/eval-config.nix") {
      system = builtins.currentSystem;
      modules = [ configuration ];
    };

  # commands for CI actions
  ci =
    let
      deploy = pkgs.writeShellApplication {
        name = "deploy";
        text = builtins.readFile ./infra/deploy.sh;
        runtimeInputs = with pkgs; [
          nixos-rebuild
          coreutils
          nix
        ];
        # TODO: satisfy shellcheck
        checkPhase = "";
      };
    in
    pkgs.symlinkJoin {
      name = "ci";
      paths = [
        deploy
        pkgs.nodejs
        pkgs.npins
        pkgs.prefetch-npm-deps
        pkgs.zizmor
      ];
    };

  shell = pkgs.mkShellNoCC {
    packages = [
      vm
      package.pythonEnv
      pkgs.nodejs
      pkgs.npins
      pkgs.zstd
      (import sources.agenix { inherit pkgs; }).agenix
      format
    ]
    ++ git-hooks.enabledPackages;

    shellHook = ''
      ${(pkgs.pre-commit-hooks {
        src = ./.;
        imports = [ ./nix/git-hooks.nix ];
        hooks.commitizen = {
          enable = true;
          stages = [ "commit-msg" ];
        };
      }).shellHook
      }
      ln -sfn ${frontend.passthru.dependencies}/node_modules frontend/node_modules
    '';
  };

  tests = pkgs.callPackage ./nix/tests { inherit module; };
}
