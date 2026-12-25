{
  description = "HW-Genie — Hero Wars automation toolkit";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs =
    { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachDefaultSystem (
      system:
      let
        pkgs = nixpkgs.legacyPackages.${system};

        # VHS 2.0 renders color emoji only from bitmap tables (sbix / CBLC+CBDT),
        # not from COLRv1 or SVGinOT. Pin Noto Color Emoji v2.038, which still
        # ships CBDT/CBLC glyphs.
        demoNotoColorEmoji = pkgs.fetchurl {
          url = "https://raw.githubusercontent.com/googlefonts/noto-emoji/v2.038/fonts/NotoColorEmoji.ttf";
          hash = "sha256-WpU+TCw8ZQw32emW6ub+8IQUhUhx4fmpFtr0xZUn8Ag=";
        };
        demoNotoColorEmojiFont = pkgs.runCommand "noto-color-emoji-2.038-demo" { } ''
          mkdir -p "$out/share/fonts"
          ln -s ${demoNotoColorEmoji} "$out/share/fonts/NotoColorEmoji.ttf"
        '';
        demoFontsConf = pkgs.writeText "hw-genie-demo-fonts.conf" ''
          <?xml version="1.0"?>
          <!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
          <fontconfig>
            <dir>${pkgs.nerd-fonts.hack}/share/fonts</dir>
            <dir>${demoNotoColorEmojiFont}/share/fonts</dir>
          </fontconfig>
        '';
      in
      {
        devShells.default = pkgs.mkShell {
          packages = with pkgs; [
            python315
            uv
            turso-cli
            sqlite
            sqlite-interactive
            git
          ];
        };

        devShells.demo = pkgs.mkShell {
          packages = with pkgs; [
            vhs
            gifsicle
            ffmpeg
            fontconfig
            zsh
            zsh-autosuggestions
            coreutils
          ];
          shellHook = ''
            export HW_GENIE_DEMO_FONTCONFIG_FILE="${demoFontsConf}"
            export HW_GENIE_DEMO_ZSH_AUTOSUGGESTIONS="${pkgs.zsh-autosuggestions}/share/zsh/plugins/zsh-autosuggestions/zsh-autosuggestions.zsh"
          '';
        };
      }
    );
}
