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
  vm-runner = pkgs.callPackage ./nix/vm-runner.nix {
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
  staging = nixos ./infra/staging.nix { };
  production = nixos ./infra/production.nix { };
  # The dedicated host and its guests. As in NixOps, every machine gets the whole network as a
  # module argument (`topology`), and each guest also gets its own entry in it (`guest`).
  dedicated-host = nixos ./infra/dedicated { topology = dedicated-topology; };
  dedicated-production = dedicated-guest "production";
  dedicated-staging = dedicated-guest "staging";
  dedicated-support = dedicated-guest "support";
  # Scripts that install the guests from the host.
  dedicated-install =
    builtins.mapAttrs
      (
        name: system:
        pkgs.callPackage ./infra/dedicated/install.nix {
          inherit system;
          guest = dedicated-topology.guests.${name};
        }
      )
      {
        production = dedicated-production;
        staging = dedicated-staging;
        support = dedicated-support;
      };
  dedicated-topology = import ./infra/dedicated/topology.nix;
  dedicated-guest =
    name:
    nixos ./infra/dedicated/guests/${name}.nix {
      topology = dedicated-topology;
      guest = dedicated-topology.guests.${name};
    };
  # Every NixOS system and guest installer above, as derivations, for CI to evaluate:
  # `nix-instantiate -A systems`, or `nix-build -A systems.<name>` for one of them.
  systems =
    builtins.mapAttrs (_: system: system.config.system.build.toplevel) {
      inherit
        staging
        production
        dedicated-host
        dedicated-production
        dedicated-staging
        dedicated-support
        ;
    }
    // pkgs.lib.mapAttrs' (name: pkgs.lib.nameValuePair "install-${name}") dedicated-install;
  nixos =
    configuration: specialArgs:
    import (pkgs.path + "/nixos/lib/eval-config.nix") {
      system = builtins.currentSystem;
      modules = [ configuration ];
      inherit specialArgs;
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

    # `shell.nix` returns this shell, so `nix-shell -A dev` looks here.
    passthru = { inherit dev; };
  };

  # Not in `shell`: it evaluates the VM test and pulls in browsers for the `webview` tests.
  dev = pkgs.callPackage ./nix/dev-shell.nix {
    inherit shell package django-env;
    postgresql = tests.vm.nodes.server.services.postgresql.package;
    root = toString ./.;
  };

  django-env =
    let
      server = tests.vm.nodes.server;
    in
    pkgs.callPackage ./nix/django-env.nix {
      inherit (server.services.nix-security-tracker) package settings secrets;
      postgresql = server.services.postgresql.package;
    };

  tests =
    let
      vm = pkgs.callPackage ./nix/tests {
        inherit module;
        # Test against the PostgreSQL version that runs in production.
        postgresql = production.config.services.postgresql.package;
      };
      server = vm.nodes.server;
      cfg = server.services.nix-security-tracker;
    in
    {
      inherit vm;
    }
    // pkgs.callPackage ./nix/tests/pytest.nix {
      inherit (cfg) package;
      inherit django-env;
      database-url = cfg.env.DATABASE_URL;
    };
}
