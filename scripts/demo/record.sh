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

missing_env=false
for name in HW_GENIE_DEMO_FONTCONFIG_FILE HW_GENIE_DEMO_ZSH_AUTOSUGGESTIONS; do
  path=${!name:-}
  if [[ -z "$path" || ! -r "$path" ]]; then
    echo "Error: $name must be set to a readable file. Run inside the demo Nix shell: nix develop .#demo -c scripts/demo/record.sh" >&2
    missing_env=true
  fi
done
if [[ "$missing_env" == true ]]; then
  exit 1
fi

for tool in vhs gifsicle; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "Error: $tool not found. Run inside the demo Nix shell: nix develop .#demo -c scripts/demo/record.sh" >&2
    exit 1
  fi
done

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

raw_gif="$work_dir/raw-demo.gif"
raw_rel=$(realpath --relative-to="$repo_root" "$raw_gif")
sed "s|^Output .*|Output $raw_rel|" scripts/demo/demo.tape > "$work_dir/demo.tape"
vhs "$work_dir/demo.tape"

gifsicle -O3 --lossy=30 --colors 128 "$raw_gif" -o "$work_dir/compressed.gif"
chmod 644 "$work_dir/compressed.gif"
mv "$work_dir/compressed.gif" docs/assets/hw-genie-demo.gif
ls -lh docs/assets/hw-genie-demo.gif
