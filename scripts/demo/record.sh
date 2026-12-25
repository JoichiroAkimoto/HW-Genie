#!/usr/bin/env bash
# Regenerate docs/assets/hw-genie-demo.gif in the pinned Nix demo environment.
#
# Usage (from the repository root):
#   nix develop .#demo -c scripts/demo/record.sh
#
# The Nix shell provides vhs, gifsicle, ffmpeg, zsh + zsh-autosuggestions,
# Hack Nerd Font and Noto Color Emoji v2.038 (CBDT/CBLC, required for VHS
# color emoji rendering). The fontconfig and VHS cache paths are isolated under
# a temporary directory so host fonts/cache cannot affect the recording.
set -euo pipefail

if [[ -z "${HW_GENIE_DEMO_FONTCONFIG_FILE:-}" ]]; then
  echo "Error: run inside the demo Nix shell: nix develop .#demo -c scripts/demo/record.sh" >&2
  exit 1
fi

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
cd "$repo_root"

work_dir=$(mktemp -d "${TMPDIR:-/tmp}/hw-genie-demo-XXXXXX")
trap 'rm -rf "$work_dir"' EXIT
export HOME="$work_dir/home"
export XDG_CACHE_HOME="$work_dir/cache"
export XDG_CONFIG_HOME="$work_dir/config"
export XDG_DATA_HOME="$work_dir/data"
export FONTCONFIG_FILE="$HW_GENIE_DEMO_FONTCONFIG_FILE"
mkdir -p "$HOME" "$XDG_CACHE_HOME" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME"

vhs scripts/demo/demo.tape

tmp_gif=$(mktemp "${TMPDIR:-/tmp}/hw-genie-gif-XXXXXX")
gifsicle -O3 --lossy=30 --colors 128 docs/assets/hw-genie-demo.gif -o "$tmp_gif"
mv "$tmp_gif" docs/assets/hw-genie-demo.gif
chmod 644 docs/assets/hw-genie-demo.gif
ls -lh docs/assets/hw-genie-demo.gif
