{
  description = "Dev shell for security-notebook-tools";

  inputs = {
    my-nixpkgs.url = "github:evictedcucumber/nixpkgs";
    nixpkgs.follows = "my-nixpkgs/nixpkgs";
  };

  outputs =
    { nixpkgs, my-nixpkgs, ... }:
    let
      pkgs = import nixpkgs {
        system = "x86_64-linux";
        overlays = [ my-nixpkgs.overlays.default ];
      };
      python = pkgs.python314;
    in
    {
      devShells.x86_64-linux.default = pkgs.mkShell {
        packages = [
          python
          pkgs.uv
          pkgs.just
          pkgs.lefthook
        ];

        UV_PYTHON = "${python}/bin/python3.14";
        UV_PYTHON_DOWNLOADS = "never";
        UV_PYTHON_PREFERENCE = "only-system";
        LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath [
          pkgs.stdenv.cc.cc.lib
          pkgs.zlib
        ];

        shellHook = ''
          uv sync --locked --inexact --quiet
          if [ -f .venv/bin/activate ]; then
            source .venv/bin/activate
          fi
          lefthook install >/dev/null
        '';
      };
    };
}
