# Demo GIF 再生成手順

このディレクトリは README に埋め込むデモ GIF (`docs/assets/hw-genie-demo.gif`) の **再現ソース** です。実 API/DB には触れません（`mock_uv.sh` がダミー出力を再生）。

## 生成物

- `docs/assets/hw-genie-demo.gif` — `vhs` で生成された GIF（約 1.2 MB 圧縮後、1100×750（テープの `Set Width 1100` / `Set Height 750` と GIF 実測の論理画面が一致）, 125 フレーム, 33.44 秒, Dracula テーマ）
- ソース: `scripts/demo/demo.tape`（VHS テープ）+ `scripts/demo/mock_uv.sh`（`uv` シム）+ `scripts/demo/record.sh`（再生成スクリプト）

> **Git LFS 見送りの根拠**: GIF は単発・約 1.2 MB（圧縮後）のみ。今後の追加予定はなく、リポジトリ肥大化の牽引にはなりません。LFS 導入の複雑さに見合わないため通常の Git 管理としています（`.gitattributes` で `*.gif binary linguist-generated` を付与）。

## 必要環境

再生成はリポジトリルートの Nix デモシェルで行います（`flake.nix` の `devShells.demo`）。

- `vhs` / `gifsicle` / `ffmpeg` / `fontconfig` / `coreutils`（`mktemp` / `mv` / `chmod` / `ls` / `sleep`）
- `zsh` + `zsh-autosuggestions`（ghost 補完）
- **Hack Nerd Font**（本文フォント）
- **Noto Color Emoji v2.038**（CBDT/CBLC ビットマップ。VHS 2.0 は sbix / CBLC+CBDT のカラー絵文字のみ描画でき、COLRv1 や SVGinOT はカラーにならないため、あえて旧バージョンを固定しています）

`record.sh` は一時ディレクトリに専用の `FONTCONFIG_FILE` / `XDG_CACHE_HOME` / `HOME` を設定するため、ホストのフォントや `~/.cache/vhs/fonts/font_index_v6.cache` の影響を受けません。`demo.tape` の `Set FontFamily "Hack Nerd Font"` が固定フォントを使い、絵文字はフォールバックで Noto Color Emoji v2.038 に解決されます。論理画面の実測 1100×750 はテープの `Set Width 1100` / `Set Height 750` と一致します。

## 再生成

**必ずリポジトリルートから実行してください**（`$PWD` 依存の相対パスを使用）。

```bash
nix develop .#demo -c scripts/demo/record.sh
```

`record.sh` が `demo.tape` の `Output` を一時ディレクトリ内の GIF に差し替えて `vhs` を実行し、`gifsicle -O3 --lossy=30 --colors 128` 圧縮と `chmod 644` の後に `docs/assets/hw-genie-demo.gif` へ `mv` します（失敗時は追跡ファイルを書き換えず一時ディレクトリを削除。BSD mktemp は末尾が XXXXXX である必要があるため `.gif` は付けません）。

テープ内の `Sleep` 値は `mock_uv.sh` の `say` 合計（約 12 秒）+ `TypingSpeed 60ms` を考慮して設定しています。クリーンアップはテープ末尾で `rm -rf "$MOCK_BIN_DIR"` を実行し、`trap` でも EXIT 時に削除します。`auth` と `daily` の間は `clear` せず改行で間を空け、両方の出力が連続して見えるようにしています。

## 収録内容

1. `uv run hw-genie auth --list` — 4 アカウント表（Arthur 436 / Morgana 178 / Elyndra 142 / Kaito 188。Arena 1位を含む黄色ハイライト、Energy over cap は赤、`Last update` は `2026-08-24 10:27:48` フル形式。Kaito は Arena 15 / GA 18 で色なし）
2. ↓ 改行3回で間を空け → `uv run hw-genie daily --account Arthur` — Hero Raid 3件 Skipping + 4件実行 → Hero Raid Results Summary → Item Raid 2回 → Soul Shop Slot 2-6 購入 5件 → Shopping Results Summary → Exchanging Soul Stones → Account Status（Energy 42/190、単体 `daily` のためステータス表示は最後の1回のみ）→ 完了。単体 `daily` はクエストを実行しません（クエスト自動完了は `multi daily` / `multi full` 側で実行されます）。入力時は `zsh-autosuggestions` によるグレー ghost 補完が表示されます

最後は `🏁 Daily Routine Completed.` から約 6.6 秒静止したあと、`uv run hw-genie multi full` を入力してグレーの ghost 補完を表示し、約 2.7 秒後に終了します（完了行から約 10.9 秒（約 11 秒））。
