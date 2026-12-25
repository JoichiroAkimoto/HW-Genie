---
name: hero-wars-auth
description: HW-Genie を使用してセッション情報を管理し、ユーザー情報を取得します。ブラウザからコピーした curl コマンドを使用して認証情報を更新できます。
---
# 認証・ユーザー情報取得 (HW-Genie 版)

## 方法1: 手動認証 (curl コピー)

### ワークフロー
1. ブラウザのネットワークタブから `api/` へのリクエストを `Copy as cURL` でコピーします。
2. 実行コマンド（コピーした curl コマンドを引数に渡します）:
   ```bash
   uv run hw-genie auth --curl 'PASTE_CURL_COMMAND_HERE'
   ```

### 便利なオプション
- `--info`, `-i`: 現在のセッション情報を再取得して最新の状態に更新します（JSON 出力の秘匿ヘッダー `x-auth-*` / `authorization` / `cookie` は伏字 `***` 表示。`--curl` / `--update` とフラグなしのヘッダー表示も同様）。
  ```bash
  uv run hw-genie auth --info -a sub1
  ```
  > **注意**: `--account` 未指定時は、アカウントが 1 件だけなら自動でそのアカウントを選びます。複数アカウントが登録されている場合はエラーになるため、`-a` で対象アカウントを指定してください。アカウントは実名（プレイヤー名）で保存され、`default` エイリアスは廃止されました。
- `--account`, `-a`: アカウントに別名を付けて保存します（例: `--account sub1`）。
- `--update`, `-u`: JSON 形式のヘッダーを直接渡して更新します。

## 保存済みアカウントの一覧表示

現在 DB に保存されているアカウント（別名）の一覧と、それぞれのステータスを確認できます。

### ワークフロー
1. 実行コマンド:
   ```bash
   uv run hw-genie auth --list
   ```
2. 出力結果から、対象とするアカウント名（Account Alias）を特定します。

### 最新ステータスを取得して表示する
`--list` は DB に保存されている値を表示します（`auth` / `auth --list --fresh` / `auth-server` の自動キャプチャ等で認証情報を保存した時点、または `multi daily` / `multi full` がクエスト・換金前に取得した有効なステータスを終了時に保存した時点の値。ステータス取得に失敗したアカウント、無効なステータスのアカウント、またはルーチンが失敗・中断したアカウント（途中キャンセルを含む）は旧値のままです）。表の `Last update` 列にはその保存時刻（取得時刻ではありません）が表示されます。
ゲームサーバーから**最新のステータス**（レベル・資源・順位）を取得して DB を更新してから
表示したい場合は `--fresh` を併用します:

```bash
uv run hw-genie auth --list --fresh
```

- 全アカウントを並列でゲーム API に問い合わせ、DB を更新した後に一覧を表示します。
- 特定アカウントのみ最新化する場合は `-a` を併用: `uv run hw-genie auth --list --fresh -a sub1`
- セッション失効等で取得に失敗したアカウントは旧値のまま表示され、警告が出力されます。

## 方法2: 自動認証キャプチャ (推奨)

### ワークフロー
1. 認証サーバーを起動:
   ```bash
   uv run hw-genie auth-server
   ```
2. Tampermonkey / Violentmonkey などに [リリース版 Userscript](https://github.com/JoichiroAkimoto/HW-Genie/releases/latest/download/hw-genie-auth-capture.user.js) をインストールします
3. Hero Wars を開くと自動的に認証情報がキャプチャされ、セッションが更新されます
4. `uv run hw-genie auth --list` で取得済みアカウントを確認します

- 通常利用はリリース版を使ってください。userscript の開発ビルド（Bun が必要）や DEV 版・ToE / Invasion ブリッジの詳細は `src/userscripts/README.md` を参照してください。ToE / Invasion の `--engine hybrid` 実行には Dev userscript（Invasion は `configGetter` 対応の 1.0.40 以降）が必要で、通常版 userscript では動作しません。Dev 版は開発中・実験的で、HW Goodwin / HWH など他ユーザースクリプトと干渉し機能を壊すリスクがあるため、ToE / Invasion 実行時のみ有効化し、終了後は無効化して通常版に戻してください。
- ポートを変更する場合は、ホスト直接起動時は `--port` または `.env` の `HW_GENIE_AUTH_PORT` で変更し、Docker Compose は `docker-compose.yml` の `ports` / `HW_GENIE_AUTH_PORT` を変更してコンテナを再作成し、Userscript は `src/userscripts/index.ts` の `AUTH_SERVER_URL` を変更して再ビルド・再インストールします。認証サーバーを使う ToE / Invasion コマンド（`toe attack` / `toe run` / `multi toe` / `invasion` / `multi invasion`）は `--auth-server-url` を指定します。

### サーバーオプション
- `--port`, `-p`: 待ち受けポートを指定（デフォルト: 8765, 環境変数 `HW_GENIE_AUTH_PORT` で上書き可能。`.env` に値がある場合はシェル環境変数より `.env` が優先されるため、`.env` を編集するか `--port` を指定します）
- `--once`: 1回認証成功後に自動終了

### 管理画面（読み取り専用）
- `http://127.0.0.1:<port>/ui` でアカウント一覧と実行履歴（`run_logs`、行クリックでログ全文）を閲覧できる。設定変更はできない（CLI / DB で行う）
- 画面と `/api/ui/*` はループバック接続のみ許可される。ホスト直接実行（`hw-genie auth-server`）では使えるが、Docker 公開ポート経由では接続元がブリッジのゲートウェイ IP と判定され 403 になる（常駐時はホスト上の CLI / DB で確認する）
