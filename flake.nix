{
  inputs = {
    self.submodules = true;
    nixpkgs.url = "github:NixOS/nixpkgs/f4b140d5b253f5e2a1ff4e5506edbf8267724bde";
    # ecc-placeopt requires LibTorch >= 2.11 (C++11 ABI), which lives in its
    # own pinned nixpkgs (torch 2.12) rather than ECC's root pin (torch 2.8).
    ecc-placeopt = {
      url = "./chipcompiler/thirdparty/ecc-placeopt";
    };
    ecc-tools = {
      url = "./chipcompiler/thirdparty/ecc-tools";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    infra.url = "github:Emin017/ieda-infra";
    # nix-eda's packaging needs its own (much newer) nixpkgs — do NOT make
    # it follow the root pin (onetbb and the newer fmt only exist there).
    nix-eda.url = "github:fossi-foundation/nix-eda/93b4808044ee1d92eb088f02e90bc9ae0b2bcf46";
  };
  outputs = inputs@{
    self, nixpkgs, flake-parts, ecc-placeopt, ecc-tools, infra, nix-eda,
  }: let
    rosettakit = {
      fetchFromGitHub,
      python3Packages,
    }: python3Packages.buildPythonPackage {
      name = "rosettakit";
      format = "pyproject";

      src = fetchFromGitHub {
        owner = "Emin017";
        repo = "RosettaKit";
        rev = "5750390b80e84c05e9f30c58df44e2a153f4c39e";
        hash = "sha256-hyDKWsQnfPVuxxBNxjdGR6AsGa/1NkdflBmwiK3Eqz0=";
      };

      # Pinned nixpkgs ships uv-build 0.8.14, which falls outside the
      # dependabot-managed version window in RosettaKit's pyproject.toml.
      # rosettakit is pure Python, so any uv-build works.
      postPatch = ''
        substituteInPlace pyproject.toml \
          --replace-fail 'uv-build>=0.10.0,<0.11.24' 'uv-build'
      '';

      build-system = with python3Packages; [ uv-build ];

      pythonImportsCheck = [ "rosettakit" ];
    };

    # kepler-formal, the GPL-3.0-only LEC engine for the lec/post_route_lec
    # steps: nix-eda's packaging with src pointed at the openecos fork.
    # Built from source for local development only: ECOS ships Apache-2.0
    # and does not redistribute kepler-formal binaries, so the derivation
    # stays on the developer's machine (no distribution, no GPL conveyance
    # obligations). The ECC runtime resolves it through
    # CHIPCOMPILER_KEPLER_FORMAL_ROOT. First build takes a while (naja and
    # its submodules compile in the nix sandbox).
    keplerFormal = {
      fetchgit,
      lib,
      nix-eda,
      system,
    }: nix-eda.packages.${system}.kepler-formal.overrideAttrs (old: {
      version = "0-unstable-2026-09-24";
      src = fetchgit {
        url = "https://github.com/openecos-projects/kepler-formal";
        rev = "d4d896705065f8a6b4457745dd25ffccfa83c301";
        hash = "sha256-zkOmBTBMkrZPLaZv2o1ZrPD4lFP9w3u8hoIOnoVGAoY=";
        fetchSubmodules = true;
      };
      meta = old.meta // {
        description = "Equivalence checking engine (GPL-3.0-only, local dev build)";
        homepage = "https://github.com/openecos-projects/kepler-formal";
        license = lib.licenses.gpl3Only;
      };
    });

    chipcompiler = {
      ecc-placeopt,
      ecc-tools,
      keplerFormal,
      rosettakit,
      yosysWithSlang,
      lib,
      makeWrapper,
      python3Packages,
    }: python3Packages.buildPythonPackage {
      name = "chipcompiler";
      format = "pyproject";

      src = with lib.fileset; toSource {
        root = ./.;
        fileset = unions [
          ./README.md
          ./chipcompiler
          ./contracts
          ./docs/examples/gcd/gcd.v
          ./docs/guides
          ./pyproject.toml
          ./uv.lock
        ];
      };

      build-system = with python3Packages; [ uv-build ];

      dependencies = with python3Packages; [
        ecc-tools
        fastapi
        klayout
        matplotlib
        numpy
        pandas
        pydantic
        pyjson5
        pyyaml
        pyarrow
        rosettakit
        scipy
        tomli-w
        tqdm
        typer
        uvicorn
        pip
      ];

      nativeBuildInputs = [ makeWrapper ];

      postFixup = ''
        wrapProgram "$out/bin/ecc" \
          --set CHIPCOMPILER_OSS_CAD_DIR "${yosysWithSlang}" \
          --set CHIPCOMPILER_ECC_PLACEOPT_ROOT "${ecc-placeopt}" \
          --set CHIPCOMPILER_KEPLER_FORMAL_ROOT "${keplerFormal}" \
          --prefix PATH : "${yosysWithSlang}/bin"
      '';

      pythonImportsCheck = [
        "chipcompiler"
        "chipcompiler.replay"
        "chipcompiler.engine"
        "chipcompiler.tools"
        "chipcompiler.cli"
      ];

      meta.mainProgram = "ecc";
    };
  in flake-parts.lib.mkFlake { inherit inputs; } {
    systems = [ "x86_64-linux" ];
    perSystem = { self', pkgs, system, config, ... }: let
      revisionManifest = builtins.fromTOML (builtins.readFile ./.github/revision.toml);
      # Build ecc-placeopt with OpenSTA enabled (cpu-opensta) against the
      # pinned ecc-tools source tree, while keeping ecc-tools' Python wheel
      # (ecc_py) strictly OpenSTA-free (IECO_ENABLE_OPENSTA=OFF).
      eccPlaceopt = ecc-placeopt.packages.${system}.default.override {
        eccToolsSourceDir = ecc-tools.outPath;
        enableOpenSta = true;
        placeoptCommit = revisionManifest.placeopt.git_commit;
        # The prebuilt PlaceOpt archive can embed a different ecc-tools revision.
        eccToolsCommit = ecc-tools.rev or null;
      };
    in {
      imports = [ ./nix/signoff.nix ];

      # buildbot-nix builds only the flake `checks` output; re-export all
      # packages and the devShell here so CI builds them.
      checks = config.packages // {
        devShell = config.devShells.default;
        revision = pkgs.runCommand "revision-check" {} ''
          ${self'.packages.list-versions}/bin/list-versions --format json >/dev/null
          ${self'.packages.list-versions}/bin/list-versions --format github >$out
        '';
      };

      packages.list-versions = pkgs.callPackage ./nix/revisions.nix {};
      packages.ecc-placeopt = eccPlaceopt;
      packages.keplerFormal = pkgs.callPackage keplerFormal {
        inherit nix-eda system;
      };
      packages.default = pkgs.callPackage chipcompiler {
        ecc-placeopt = eccPlaceopt;
        ecc-tools = ecc-tools.packages.${system}.default;
        keplerFormal = self'.packages.keplerFormal;
        rosettakit = pkgs.callPackage rosettakit {};
        yosysWithSlang = infra.packages.${system}.yosysWithSlang;
      };

      apps.list-versions = {
        type = "app";
        program = "${self'.packages.list-versions}/bin/list-versions";
      };

      devShells.default = pkgs.mkShell.override {
        stdenv = pkgs.ccacheStdenv;
      } {
        NIX_LD = pkgs.lib.fileContents "${pkgs.stdenv.cc}/nix-support/dynamic-linker";
        NIX_LD_LIBRARY_PATH = "${pkgs.lib.makeLibraryPath (with pkgs; [
          stdenv.cc.cc.lib
          zlib
          expat
          cairo
          fontconfig
          freetype
          libpng
          pixman
          libxcb
          xorg.libX11
          xorg.libXext
          xorg.libXrender
          glib
        ])}";
        CHIPCOMPILER_OSS_CAD_DIR = "${infra.packages.${system}.yosysWithSlang}";
        CHIPCOMPILER_ECC_PLACEOPT_ROOT = "${eccPlaceopt}";
        CHIPCOMPILER_KEPLER_FORMAL_ROOT = "${self'.packages.keplerFormal}";
        # inputsFrom will add python3.13 to the environment. Using rawBuildInputs and rawNativeBuildInputs to avoid that.
        buildInputs = ecc-tools.packages.${system}.default.rawBuildInputs;
        nativeBuildInputs = ecc-tools.packages.${system}.default.rawNativeBuildInputs ++ [
          pkgs.uv
          config.packages.signoff-tools
        ];
        shellHook = ''
          export CCACHE_DIR="$PWD/.ccache"
          export ECC_REPO_ROOT="$PWD"
        '';
      };
    };
  };
}
