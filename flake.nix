{
  description = "A flake for endscopetool";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
    git-hooks = {
      url = "github:cachix/git-hooks.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    flint = {
      url = "github:notashelf/flint";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    {
      self,
      nixpkgs,
      git-hooks,
      flint,
      ...
    }:
    let
      forEachSystem = nixpkgs.lib.genAttrs nixpkgs.lib.systems.flakeExposed;
      pkgsFor = system: nixpkgs.legacyPackages.${system};
      deps = pkgs: ps: [
        (
          if pkgs.stdenv.hostPlatform.isLinux then ps.opencv4.override { enableGtk3 = true; } else ps.opencv4
        )
        ps.numpy
        ps.pillow
        ps.trio
      ];
      testDeps = ps: [
        ps.pytest
        ps.pytest-trio
      ];
    in
    {
      packages = forEachSystem (
        system:
        let
          pkgs = pkgsFor system;
          python = pkgs.python313;
        in
        {
          default = python.pkgs.buildPythonApplication {
            pname = "endscopetool";
            version = "2";
            pyproject = true;
            src = ./.;
            nativeBuildInputs = [
              python.pkgs.setuptools
            ];
            nativeCheckInputs = [
              python.pkgs.pytestCheckHook
              python.pkgs.pytest-trio
            ];
            dependencies = deps pkgs python.pkgs;
            # nixpkgs packages opencv4 under the "opencv" dist name, while PyPI uses "opencv-python".
            pythonRemoveDeps = [ "opencv-python" ];
            buildInputs = pkgs.lib.optionals pkgs.stdenv.hostPlatform.isLinux [ pkgs.gtk3 ];
          };
        }
      );

      apps = forEachSystem (system: {
        default = {
          type = "app";
          program = "${self.packages.${system}.default}/bin/endscope";
        };
      });

      checks = forEachSystem (
        system:
        let
          pkgs = pkgsFor system;
          python = pkgs.python313;
          python-with-mypy = python.withPackages (
            ps:
            (deps pkgs ps)
            ++ (testDeps ps)
            ++ [
              ps.mypy
              ps.types-pillow
            ]
          );
        in
        {
          pre-commit-check = git-hooks.lib.${system}.run {
            src = ./.;
            hooks = {
              nixfmt.enable = true;
              mdformat.enable = true;
              mypy = {
                enable = true;
                settings = {
                  binPath = "${python-with-mypy}/bin/mypy";
                };
              };
              ruff.enable = true;
              ruff-format.enable = true;
              yamlfmt = {
                enable = true;
                settings.lint-only = false;
              };
              flint = {
                enable = true;
                name = "flint";
                entry = "${flint.packages.${system}.default}/bin/flint --fail-if-multiple-versions";
                files = "flake\\.(nix|lock)$";
                pass_filenames = false;
              };
            };
          };

          smoke-test = pkgs.runCommand "endscopetool-smoke-test" { } ''
            ${self.packages.${system}.default}/bin/endscope \
              --fake --headless --duration 0.5 --debug \
              --fake-loss 0.02 --fake-latency 5 --fake-jitter 10
            touch $out
          '';
        }
      );

      formatter = forEachSystem (
        system:
        let
          pkgs = pkgsFor system;
          config = self.checks.${system}.pre-commit-check.config;
          script = ''
            ${pkgs.lib.getExe config.package} run --all-files --config ${config.configFile}
          '';
        in
        pkgs.writeShellScriptBin "pre-commit-run" script
      );

      devShells = forEachSystem (
        system:
        let
          pkgs = pkgsFor system;
          python = pkgs.python313;
          pre-commit-check = self.checks.${system}.pre-commit-check;
        in
        {
          default = pkgs.mkShell {
            inherit (pre-commit-check) shellHook;
            buildInputs = pre-commit-check.enabledPackages;
            packages = (pkgs.lib.optionals pkgs.stdenv.hostPlatform.isLinux [ pkgs.gtk3 ]) ++ [
              flint.packages.${system}.default
              (python.withPackages (ps: (deps pkgs ps) ++ (testDeps ps)))
            ];
          };
        }
      );
    };
}
