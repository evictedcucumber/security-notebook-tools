{
  description = "Dev shell for security-notebook-tools";

  inputs = {
    my-nixpkgs.url = "github:evictedcucumber/nixpkgs";
    nixpkgs.follows = "my-nixpkgs/nixpkgs";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, my-nixpkgs, flake-utils }:
    flake-utils.lib.eachSystem [ "x86_64-linux" ] (system:
      let
        pkgs = import nixpkgs {
          inherit system;
          overlays = [ my-nixpkgs.overlays.default ];
        };
        python = pkgs.python314;
      in
      {
        devShells.default = pkgs.mkShell {
          packages = [ python pkgs.uv ];

          UV_PYTHON = "${python}/bin/python3.14";
          UV_PYTHON_DOWNLOADS = "never";
          UV_PYTHON_PREFERENCE = "only-system";
          LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath [ pkgs.stdenv.cc.cc.lib pkgs.zlib ];

          shellHook = ''
            uv sync --locked --inexact --quiet
            if [ -f .venv/bin/activate ]; then
              source .venv/bin/activate
            fi
          '';
        };
      });
}
