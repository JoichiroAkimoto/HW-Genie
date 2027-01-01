---
name: web-gift
description: HW-Genie を使用して Web Gift リンクを公式コミュニティ API・Solfors・補助ソースから同期し、アカウント別の未取得リンク（有効期限・残り時間・報酬内容）を表示し、userscript 経由の受取結果を確認します。
---
# Web Gift Skill (HW-Genie 版)

## ワークフロー
> **Tip**: 複数アカウントを使用している場合は、事前に `uv run hw-genie auth --list` で正しいアカウント別名を確認してください。

1. **取得・マージの確認（DB 書き込みなし）**:
   ```bash
   uv run hw-genie web-gift sync --dry-run
   ```
   - ソース別件数と警告（1 ソース失敗しても他ソースで継続）を表示します。全ソース失敗時は exit 1 です。
   - 期限切れ候補・アフィリエイト行（`status != normal`）は除外されます。
   - 公式コミュニティ API の投稿は URL に `nx_source` マーカーがある gift のみ候補にし、bare な `?gift_id=...` はスキップします。補助ソース（levvvel / hw-simulator）の bare URL は `nx_source` 付きの公式 URL へ正規化します（既存クエリパラメータは保持します。単一の非空 `nx_source` のみを持つ URL は変更しません。空・空白のみの `nx_source` や重複マーカーは既定値または既存の非空マーカーに整理し、Facebook URL では `payload` 内の空・空白 `nx_source` を既定値へ置換し、`payload` に非空マーカーがあればトップレベルの重複マーカーを除去します。正規化後に URL 長上限（1024 文字）を超える場合は追加クエリを省略した最短の正規 URL にフォールバックします）。
2. **カタログ同期**:
   ```bash
   uv run hw-genie web-gift sync
   ```
   - `web_gift` を upsert し、期限切れ行・`HW_GIFT_KEEP_DAYS` 超過行を物理削除します（`web_gift_claim` は受取履歴として保持され、gift 行削除では削除しません）。
3. **アカウント別の未取得リンク確認**:
   ```bash
   uv run hw-genie web-gift status -a <アカウント名>
   uv run hw-genie web-gift status -a <アカウント名> --dry-run
   uv run hw-genie web-gift status -a <アカウント名> --raw
   uv run hw-genie multi web-gift --dry-run
   uv run hw-genie multi web-gift
   ```
   - 有効期限・残り時間・報酬内容を表示します。`--raw` は JSON です。
   - `web-gift status` / `multi web-gift` はソース失敗（全ソース失敗を含む）を警告のみとして保存済みカタログを表示し exit 0 です。同期中の期限切れ削除・保護対象 gift の更新・retention prune・保護対象 gift 判定用の同期中 `load_catalog` 失敗などの補助的な処理は best-effort で、失敗しても警告のみで継続し exit 0 です。一方、カタログの `upsert_catalog` 失敗・同期全体が例外終了する場合・アカウント解決失敗・status 表示時のカタログ読み出し失敗（`get_pending_gifts` 等）は exit 1 です。
   - 期限切れ・`claimed` / `already` / `expired`・`error` 3 回到達済みのリンクは表示しません。
   - `--dry-run` は同期せず保存済みカタログを読みます（multi も同様）。
4. **受取結果の確認**:
   ```bash
   uv run hw-genie web-gift result -a <アカウント名>
   ```
   - auth-server の `POST /gifts/result` で記録できる status は `claimed` / `already` / `error` です（`expired` は HTTP API では受け付けず、gift 行の期限切れ削除は同期時に行います。内部 `record_claim(status="expired")` 等の既存 `expired` 履歴は `web-gift result` の表示対象です）。userscript 自体は `expired` を送信せず、`claimed` / `already` / `error` のみを報告します。`web_gift_claim` は履歴として保持され、gift 行削除では削除されません。

## userscript の挙動
- 通常版: auth-server の `GET /gifts/latest` を 60 分間隔（`localStorage["hw-genie-gift-pull-minutes"]` で 30/60 設定可、表示中タブのみ）で pull し、コンパクトなパネルにリンクを提示します（gift_id・残り時間・報酬を1行表示し、期限と全文は行のホバーで確認）。自動遷移・自動受取はしません（「開く」を手動クリックした場合のみ同一タブで遷移）。パネルには現在の URL の `gift_id` と active claim の gift は表示せず、表示対象が無ければパネルを消します。パネルの `×` でタブセッション中は非表示にできます（`sessionStorage["hw-genie-gift-panel-dismissed"]`。書き込み不可でも同一ページ内は非表示を維持）。
- DEV 版: `localStorage.setItem("hw-genie-gift-auto-claim", "1")` でオプトインした場合のみ、経路 A（gift URL へ遷移）を 1 tick 1 件ずつ実行します。`hw-genie-gift-auto-claim-paused = "1"`・非表示タブ・リロードクールダウン中は実行しません。
- `registration` / `mailGetAll` を XHR インターセプタで観測し、新規 freebie 報酬メールが出れば `claimed`、期限内で新規メールが無ければ `already`、30 秒以内に観測できなければ `error` を報告します（400/404 は再送しません。userscript は `expired` を送信しません）。
- 現在のページ URL に `gift_id` が付いている場合や `registration` の `args.giftId` を観測した場合は、active claim を採用/更新してその gift を追跡対象にし、同じ観測で結果を報告します。採用時は `POST /gifts/observe` に URL（Web タブの現在の URL が `www.hero-wars.com` で、かつ URL の `gift_id` が対象 gift と一致する場合のみその href、それ以外は `https://www.hero-wars.com/?nx_source=group_posting&gift_id=<id>`）を通知します。`/gifts/observe` は既存カタログ行を `nx_source` 無し URL でも更新し、カタログに無い gift は URL（Facebook は `payload` 内）に `nx_source` マーカーがある場合のみ新規登録します（無い場合は 400）。userscript は `www.hero-wars.com` / `heroes-wb.nextersglobal.com` でのみ実行され、Facebook URL / `payload` はカタログ側の識別用です。同じページロード中は、成功または恒久 4xx は gift ごとに 1 回（恒久 4xx 後は同一ページで再観測しない）、一時的な失敗 408/429/5xx・ネットワークは再試行します。観測は best-effort で、恒久 4xx は無視して結果報告や pending キューをブロックしません。
- 期限は、まず各ソースの明示期限（公式本文の「until/till/... UTC」、`created_at` がある投稿/ソースの「works N hours」、Solfors の `expires_at`/`expires`、補助ソースの `data-gift-expires-at` や日時指定）をソース優先度順で採用します。`created_at` が無い投稿/ソースの「works N hours」は `now` 基準の派生期限（明示扱いにしない）で、補助ソース等の明示期限があればそちらを優先します。明示期限が無い場合は `created_at + 48h`、`created_at` も無ければ観測時刻 + 24h を派生期限とし、同期で既存の未来の派生期限は延長しません。Solfors RSC の `$D` 付き日時も ISO-8601 として解釈します。

## 定期実行（自動同期）
`web-gift sync` は冪等なので、30〜60 分間隔での定期実行を推奨します（Solfors は20〜30分で反映、期限切れは同期時に削除されます）。

- 実行コマンド: `uv run hw-genie web-gift sync`（コンテナ環境などでは利用環境に合わせて実行してください）。
- スケジューラは cron / systemd timer / CI scheduled workflow / エージェントの automation など、実行環境に合わせて選んでください。
- 実行にはリポジトリの `.env`（Turso 設定など）と DB への書き込み権限が必要です。
- ログ出力先や実行ユーザーの `PATH` は、スケジューラの実行環境に合わせて設定してください。
- 定期実行後は `uv run hw-genie web-gift status -a <アカウント名>` や `uv run hw-genie web-gift result -a <アカウント名>` で反映・受取結果を確認できます。

## 注意
- Facebook 版ギフトはカタログに記録・識別のみ行い、Web タブには配布しません。
- 認証切れ時は新しい `curl` の提供または `auth-server` の起動を促してください。
- 実在のプレイヤー名・アカウント名をコード・ドキュメント・テストに書かないでください（例は `Alice` / `Bob` / `Carol` / `Dave`）。
