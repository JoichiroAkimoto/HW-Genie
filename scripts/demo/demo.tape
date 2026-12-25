# HW-Genie README demo GIF source.
# Re-records docs/assets/hw-genie-demo.gif from canned output (no real API calls).
#
# Usage: リポジトリルートで Nix のデモ環境から実行する（相対パスがルート基準のため）。
#   nix develop .#demo -c scripts/demo/record.sh
#
# The demo shell pins vhs / gifsicle / ffmpeg / zsh / zsh-autosuggestions,
# Hack Nerd Font, and Noto Color Emoji v2.038 (CBDT/CBLC; VHS 2.0 renders color
# emoji only from bitmap tables), and isolates the fontconfig/VHS cache.
#
# Notes:
#   - 実API/DBは叩かない（scripts/demo/mock_uv.sh がダミー出力を再生）。
#   - フォントは Hack Nerd Font（カラー絵文字は Noto Color Emoji v2.038 にフォールバック）。
#   - Sleep 値は mock 内部の say 合計(~12s) + TypingSpeed を考慮して設定。
#   - --iterations 等の実行例は本GIFでは簡潔さのため daily の固定出力に絞っている。
#   - 圧縮: vhs 生成後に `gifsicle -O3 --lossy=30 --colors 128` で約 30-40% 削減

Output docs/assets/hw-genie-demo.gif

Set Shell zsh
Set FontFamily "Hack Nerd Font"
Set FontSize 16
Set Width 1100
Set Height 750
Set Framerate 12
Set Theme Dracula
Set Padding 24
Set Margin 32
Set MarginFill "#2b2158"
Set WindowBar Rings
Set BorderRadius 12
Set TypingSpeed 60ms
Set CursorBlink false

Hide
Type 'MOCK_BIN_DIR=$(mktemp -d "${TMPDIR:-/tmp}/hwg-vhs-XXXXXX") || { echo "mock setup failed" >&2; exit 1; } && cp "$PWD/scripts/demo/mock_uv.sh" "$MOCK_BIN_DIR/uv" && chmod +x "$MOCK_BIN_DIR/uv" && export PATH="$MOCK_BIN_DIR:$PATH"'
Enter
Type 'trap "rm -rf $MOCK_BIN_DIR" EXIT'
Enter
Type 'if [[ -n "${HW_GENIE_DEMO_ZSH_AUTOSUGGESTIONS:-}" && -f "$HW_GENIE_DEMO_ZSH_AUTOSUGGESTIONS" ]]; then source "$HW_GENIE_DEMO_ZSH_AUTOSUGGESTIONS"; elif command -v brew >/dev/null 2>&1 && [[ -f "$(brew --prefix 2>/dev/null)/share/zsh-autosuggestions/zsh-autosuggestions.zsh" ]]; then source "$(brew --prefix 2>/dev/null)/share/zsh-autosuggestions/zsh-autosuggestions.zsh"; elif [[ -f /opt/homebrew/share/zsh-autosuggestions/zsh-autosuggestions.zsh ]]; then source /opt/homebrew/share/zsh-autosuggestions/zsh-autosuggestions.zsh; elif [[ -f /usr/local/share/zsh-autosuggestions/zsh-autosuggestions.zsh ]]; then source /usr/local/share/zsh-autosuggestions/zsh-autosuggestions.zsh; elif [[ -f /usr/share/zsh-autosuggestions/zsh-autosuggestions.zsh ]]; then source /usr/share/zsh-autosuggestions/zsh-autosuggestions.zsh; fi'
Enter
Type 'export PS1="%F{green}➜%f %F{cyan}~/dev/HW-Genie%f $ "'
Enter
Type 'HISTFILE="$MOCK_BIN_DIR/.zsh_history" && touch "$HISTFILE"'
Enter
Type 'print -s "uv run hw-genie auth --list"'
Enter
Type 'print -s "uv run hw-genie daily --account Arthur"'
Enter
Type 'print -s "uv run hw-genie multi full --help"'
Enter
Type 'clear'
Enter
Show

Type "uv run hw-genie auth --list"
Enter
Sleep 5500ms

Enter
Sleep 300ms
Enter
Sleep 300ms
Enter
Sleep 800ms

Type "uv run hw-genie daily --account Arthur"
Enter
Sleep 16500ms

Sleep 2000ms

# 匂わせ: 次に multi full を実行しそうなところで止める
Type "uv run hw-genie multi full"
Sleep 1200ms

Sleep 1500ms

Hide
Type 'rm -rf "$MOCK_BIN_DIR" 2>/dev/null'
Enter
