---
name: library
description: HW-Genie の Library ID（アイテム・ヒーロー・スキル名）マスタを取得・キャッシュし、CLI の ID 表示を名称に解決します。ショップ・クエスト報酬・インベントリ表示の前に同期します。
---
# Library マスタ取得・名称解決 Skill (HW-Genie 版)

## ワークフロー

1. **トリガー**: ユーザーが「アイテム名を表示したい」「ライブラリを更新」「マスタを同期」等を指示した場合、または未登録 ID の表示を改善したい場合に起動します。
2. **初回セットアップ**: ゲームページのブラウザ DevTools で `window.NXFlashVars.index_url` を確認し、`lib_index` と `locales_index` の URL を指定して同期します。
   ```bash
   uv run hw-genie library sync \
     --lib-index-url '<NXFlashVars.index_url.lib_index>' \
     --locales-index-url '<NXFlashVars.index_url.locales_index>' \
     --locale en
   ```
   - オフラインの場合は `--lib-file <lib.json(.gz)> --locale-file <en.json(.gz)>` で取り込めます。
   - 初回の取得元は `data/library.json` のメタデータに保存され、以降は引数なし `uv run hw-genie library sync` で再利用できます（ゲーム更新で index hash が変わった場合は新しい URL を指定してください）。
3. **状態確認**:
   ```bash
   uv run hw-genie library status
   uv run hw-genie library status --json
   ```
4. **表示への反映**: キャッシュから名称を解決するのは次の表示です。未登録・未取得 ID は `libId N` 等の ID 表示にフォールバックします（コマンド引数として再利用する `--heroes` 等の ID 出力は除く）。
   - `inventory` / `inventory --all`、`consumable run` の報酬（`category:id` を名称化）、`quests` 等の報酬（`format_reward`）、`fates-wish` / `seers-game` の報酬
   - ショッピング購入ログ（`hero-shopping` / `consumable` / `multi daily` のコンパクト集計 / runner の reward note）
   - `skill status` / `skill up` / `multi skill-up` のヒーロー・スキル表示、`element-gift` のヒーロー名・コイン名
   - `hero-raid` / `item-raid` のミッション名、`arena` / `asgard-raid` / `invasion` / `challenge` / `toe` のチーム・防衛編成・hero/pet/banner/favor 表示
   ```bash
   uv run hw-genie inventory -a <アカウント名> --all
   ```

## キャッシュ仕様
- 保存先: `data/library.json`（git 管理するローカルキャッシュ。git 追跡され checkout に含まれます。Turso には同期しません）。更新は自動実行せず、必要時に `uv run hw-genie library sync` を手動実行し、1 行の minified JSON を整形して差分を確認してからコミットします（例: `diff -u <(git show HEAD:data/library.json | python3 -m json.tool) <(python3 -m json.tool data/library.json)`）。
- 内容: カテゴリ別 `ID → 名称` の正規化マップ、locale、取得日時、取得元 URL/ファイルパス。
- `library status --json` / `library sync --json` はカテゴリ別件数 `counts` に加え、`heroMaster` / `pet` と `hero` の ID 重複を除いた `total` を返します。
- 破損時は警告を 1 回出して ID 表示へフォールバックします（CLI は落ちません）。未作成時は警告なしで ID 表示へフォールバックします。
- index エントリの `size` / `md5` を検証してから保存します。ネットワーク・検証エラー時は既存キャッシュを変更しません。
