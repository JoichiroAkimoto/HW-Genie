---
name: quest-status
description: HW-Genie を使用して未完了のデイリー等クエストの状態を取得・表示します。--execute で QUEST_OPERATIONS 登録済みのデイリーとギルドクエスト（Sparks of Power）、ギルド活動のグリフ強化（heroEnchantRune）を自動完了（操作実行＋questFarm 報酬受領）することもできます。
---
# クエスト状態 Skill (HW-Genie 版)

## ワークフロー
> **Tip**: 複数のアカウントを使用している場合は、事前に `uv run hw-genie auth --list` で正しいアカウント別名を確認することを推奨します。

1. **トリガー**: ユーザーが「今日のデイリーを確認」「未クリアのクエストを見せて」等と指示した場合に起動します。
2. **実行**:
   - デフォルト（未完了のみ表示）で、対象アカウントを指定して実行します。
   ```bash
   uv run hw-genie quests -a <ACCOUNT>
   ```
   - 完了済みも含めて確認したい場合:
   ```bash
   uv run hw-genie quests -a <ACCOUNT> --show-all
   ```
   - カテゴリで絞り込みたい場合:
   ```bash
   uv run hw-genie quests -a <ACCOUNT> --category daily
   uv run hw-genie quests -a <ACCOUNT> --category weekly
   uv run hw-genie quests -a <ACCOUNT> --category guild
   uv run hw-genie quests -a <ACCOUNT> --category main
   uv run hw-genie quests -a <ACCOUNT> --category event
   uv run hw-genie quests -a <ACCOUNT> --category battlepass
   uv run hw-genie quests -a <ACCOUNT> --category one_time
   ```
   - 生 JSON を確認したい場合:
   ```bash
   uv run hw-genie quests -a <ACCOUNT> --raw
   ```
   - **破壊的操作**（デイリークエスト自動完了）: `--execute` で QUEST_OPERATIONS に登録済みの未完了デイリー（10007/10024/10028/10030/10023）を、操作 API（強化・召喚・購入）→ questFarm で自動クリアします。`guild_glyph_defaults.enabled=true` のアカウントでは、ギルド活動のグリフ強化（`heroEnchantRune`）も実行します（下記）。各ステップ実行前に y/n 確認が入るため、自動実行は追加で `--yes` を指定します（例: `uv run hw-genie quests -a <ACCOUNT> --execute --yes`）。
   ```bash
   # 実行プランだけ確認（何も実行しない）
   uv run hw-genie quests -a <ACCOUNT> --dry-run
   # 確認プロンプト付きで実行
   uv run hw-genie quests -a <ACCOUNT> --execute
   # 確認なしで自動実行（要 --execute）
   uv run hw-genie quests -a <ACCOUNT> --execute --yes
   ```
   - **全アカウント一括自動完了**: `multi quests` で全アカウントの `enabled` クエストを単一プロセス並列で自動完了します（各アカウントで `--execute --yes` 相当の非対話実行。実行可否はアカウントごとの `quest_defaults` がゲート）。`--dry-run` で予行確認、失敗アカウントがあれば exit 1:
   ```bash
   uv run hw-genie multi quests            # 全アカウントの enabled クエストを自動完了
   uv run hw-genie multi quests --dry-run  # 実行プランのみ表示（何も実行しない）
   uv run hw-genie multi quests account1 account2  # 対象を限定
   ```
   `--dry-run` は計画表示をアカウント順に保つため逐次実行されます（`--parallel` を指定しても dry-run では無視され 1 が強制されます）。実行後のサマリ表には `quest_defaults` / `quest_guild_defaults` で無効のため対象外としたクエスト数を示す ⏭️ Skipped 列も表示されます（Skip 通知はアカウントごとに 1 行へ集約）。dry-run のサマリは「✅ N account(s) planned」と表示されます（何も実行していないため）。クエスト失敗があるアカウントがある場合は exit 1 で終了します（dry-run では失敗扱いになりません）。
   - **daily / full ルーチンに自動統合**: `multi daily` と `multi full` は実行後に、各アカウントの `quest_defaults.enabled` クエストを自動完了します（非対話。クエスト失敗は報告のみでルーチン自体は exit 0。未初期化アカウントは何も実行されません）。実行後のサマリ表には、アカウントごとのクエスト成功数/失敗数を示す `Quest ✅/❌` 列（`2/0` 形式）も表示されます。
   - **実行可否はアカウントごとに** `account_configs` の `quest_defaults` で制御します。初期状態は全クエスト無効（`enabled: false`）で、`--init-defaults`（または初回 `--execute`）で未初期化アカウントにのみ自動投入されます。**投入時に各操作ステップのデフォルト引数（heroId/titanId 等の共有値）と `note`（操作 RPC 名の連結メモ、例: `"shopBuy → titanArtifactLevelUp"`）も一緒に補完**され、コード側レシピの変更の影響を受けないアカウント設定として固定されます（`note` は DB JSON の可読性用で実行・引数上書きには影響しません）。有効化・引数上書きは **対話的ウィザード `--edit-defaults`**（推奨）か `--set-default` で行います:
   ```bash
   # 初期設定を投入（enabled:false ＋ デフォルト引数・note を追加。既存設定は保持）
   uv run hw-genie quests -a <ACCOUNT> --init-defaults

   # 対話的ウィザード（TTY では rich による全画面リフレッシュ表示）
   uv run hw-genie quests -a <ACCOUNT> --edit-defaults
   #  例: ⚙️  quest_defaults for Alice
   #      ┌─────────────┬───────────────┬───────────────────────┬─────────┐
   #      │ # │ ID   │ Quest                    │ Operations (note) │ Status  │
   #      ├─────────────┼───────────────┼───────────────────────┼─────────┤
   #      │ 1 │ 10007 │ Perform 1 summon in...  │ gacha_open         │ ⏸️ disabled │
   #      │ 3 │ 10024 │ Level up any Hero's...  │ heroArtifactLevelUp│ ⏸️ disabled │ ← 番号選択
   #      │ 4 │ 10028 │ Level up any Titan...   │ shopBuy → titan... │ ⏸️ disabled │
   #      └─────────────┴───────────────┴───────────────────────┴─────────┘
   #        Configure 10024 …:
   #          1. enabled (current: false)   ← 番号選択
   #          2. heroId (current: 61)
   #        （enabled は 1. true / 2. false の番号選択、他キーは値入力）
   #  q: 終了、b: クエスト一覧に戻る。選択のたびに画面が更新され必要な情報だけが残る。
   #  ※ note は一覧に参照表示されるのみで編集対象外。非TTY ではスクロール表示。

   # ID 指定で直接設定（スクリプト向け）
   uv run hw-genie quests -a <ACCOUNT> --set-default 10024 enabled true
   uv run hw-genie quests -a <ACCOUNT> --set-default 10028 titanId 4022
   ```
   - 10007（Soul Atrium 召喚）は消費が大きいため `QUEST_OPERATIONS` 自体が `enabled: false` で、`quest_defaults` でも有効化しない限り実行されません。
- **ギルドクエスト（「Obtain xxx Sparks of Power」等、2000xxxx/2001xxxx ファミリ）**: ID が日次・アカウントで動的なため `QUEST_OPERATIONS` の固定 ID 登録ではなく `quest_guild_defaults`（config キー `quest_guild_defaults`）で制御します。`--init-defaults` で `enabled:false`＋`heroId`（既定 38）を自動投入し、`--set-default guild enabled true` で有効化します:
    ```bash
    uv run hw-genie quests -a <ACCOUNT> --set-default guild enabled true
    ```
    claimable（state=2）のギルドクエスト報酬受領は設定に関係なく常時実行されますが、**自動受領しない報酬があります**（スタミナ・ポータルは手動管理のため除外。原則報酬内容で判定し ID ローテーション対応。旧ID {20010002, 20010005} のみ互換フォールバックとして ID でも除外するが、旧IDに明確な非対象報酬が載っている場合は取得する）: stamina（エナジー回復。例 20010002 / 20010008 の stamina 200）、refillable 45（ポータル。例 20010005 / 20010011）は questFarm による claim 対象から除外され、実行時は `Skipping claim for 20010008 ... (manual-keep: ...)` と表示されます（dry-run では `SKIP (manual-keep: ...)`）。なお除外判定はデイリー/ギルド共通で、デイリーの stamina/ポータル報酬も対象となる（将来 10038/10039 等が登録された場合の安全装置。現状未登録のため実質ギルドのみに作用）。オラクルカード・SOUL クリスタル・Artifact Chest Key（consumable 45。refillable 45 のポータルとは別物のため取得する）等は取得します。除外対象のギルドクエストは未受領のまま残ります。進行中（state=1）のものは有効時のみ heroTitanGift レシピ（10023 と同一: LevelUp ×2 → Drop）を実行して Sparks of Power を獲得、その後 questGetAll を取り直して state=2 になったものをまとめて受領します。レシピは**1 ゲームデイ（userGetInfo の nextDayTs から求めた今日のサイクル開始時刻ベース）に 1 セットのみ**実行されます（進捗には依存しない時刻ベースの 1 日 1 回ガード。ギルドクエストはギルド全体の累積ポイントで達成するため、1 セット実行後に達成分を受領するだけで繰り返し実行はしません）。実行記録は `last_recipe_at`（最後にレシピを実行した Unix 秒）に保存され、これが今日のサイクル開始時刻（nextDayTs − 86400）以上なら「今日は実行済み」とみなしてスキップされます（nextDayTs が取れない環境ではガード無効＝毎回実行）。レシピ失敗（資源不足等）時は `last_recipe_at` を記録しないため、次の実行機会に再試行できます（成功済みステップからではなく 1 セット全体を再実行するため Gift 資源を再消費します）。デイリー 10023（同一レシピ）の成功も「今日の実行済み」として `last_recipe_at` に記録されます（Gift 資源の二重消費防止）。なお 10023 は達成条件が小さく 1 回目の LevelUp で達成（claimable）になった場合でも、Sparks 稼ぎのレシピ全体（LevelUp ×2 → Drop）を中断せず最後まで実行します（報酬 claim は達成検知時に 1 回のみ。1 ステップだけで終えて「実行済み扱い」になるのを防ぐため）。旧方式（`recipe_runs` / `max_recipes`）で管理していたアカウントは `last_recipe_at` 未設定のため移行初日のみ 1 回追加で実行されます（以後は 1 日 1 回に収束）。ギルドクエストが 0 件の日（月 1 回程度）は自動スキップされます。`multi quests` / `multi daily` / `multi full` にも同じロジックが組み込まれています。
   - **フォールバック候補（candidates）**: 操作失敗時の再試行候補として `quest_defaults[qid].candidates`（優先度順の dict リスト）を設定できます。リソース不足エラー（`NotEnough` 等、`FALLBACK_ERROR_NAMES`）時に各候補の引数を args へマージして自動リトライし、成功した場合は報酬受領まで続行します。全候補失敗は失敗報告になります。スタミナ不足等の非リソース系エラーでは試行しません（heroId/slotId の変更では解決しないため）。設定例（10024 が資源不足で失敗した場合に heroId:53 / slotId:2 で再試行する）:
   ```bash
   uv run hw-genie quests -a <ACCOUNT> --set-default 10024 candidates '[{"heroId": 53, "slotId": 2}]'
   ```
   - アカウント固有の操作引数は `account_configs` の `quest_defaults` で上書き可能です。上書きキーはステップの args に**既に存在するキー**にのみ適用され（誤ったキーは警告）、マルチステップ（10028 等）では該当する全ステップに適用されます。
   - 10028（Titan Artifact）の `shopBuy` は実行時に **shopGetAll の実在庫から reward/cost を動的解決**します（取得は実行単位で 1 回にキャッシュされ複数クエスト間で共有）。在庫取得失敗（認証以外）時のみコード既定値へフォールバックし、**指定 shop / slot が在庫に無い、または指定 slot が購入済み（bought）の場合は実行せず失敗報告**します（固定 reward での NotAvailable 送信を防止）。購入スキップ運用（10028 専用）: `quest_defaults[10028]` が `enabled:true` かつ `slot` キーありで null 相当 または `amount` キーありで 0 のとき（OR）、1 段目 `shopBuy` をスキップし 2 段目 `titanArtifactLevelUp` のみ実行します（手持ちフラグメントで強化だけ行う魔法値運用。`amount 0` 推奨、`slot null` も可、どちらでもスキップ。`enabled:false` は全体停止）。受理エイリアスの全集合: slot 側は `None` / `"null"` / `"none"` / `"nil"` / `""`（前後空白除去・大文字小文字無視なので `" NULL "` も可）、amount 側は `0` / `0.0` / `"0"` / `"0.0"` / `" 0 "`（前後空白許容。bool の `True`/`False` は数値とみなさず除外）。スキップ**しない**もの: `slot=0`（有効 slot 扱い）、`amount=None` / `amount=""` / `amount=-1`、`shopId=None`（正常 slot/amount なら無関係）、キー欠損（`slot` や `amount` 自体が未設定。`{"enabled": true}` だけではスキップしない）。手持ち不足でレベルアップが失敗したら購入フォールバックせず失敗報告で止めます。スキップで残りステップが 0 になった場合も黙って落とさず失敗報告します（dry-run の計画表示にも残る）。
- **ギルド活動（グリフ強化で 700 アクティビティポイント）**: 1 日 1 回、グリフ（ルーン）を 1 つ強化するとギルド活動ポイントを獲得できます。クエスト ID に紐づかない独立操作のため、`quest_defaults`（int キー）ではなく **`guild_glyph_defaults`**（config キー `guild_glyph_defaults`、初期状態 `enabled:false`）で制御します。`--init-defaults` で `enabled:false` ＋ 既定引数（`heroId` 46 / `tier` 2 / `items` `{"consumable": {"1": 1}}`）と `note` を投入し、`--set-default glyph ...` で上書き・有効化します:
    ```bash
    # 有効化（既定の対象は heroId=46 の tier=2（3 番目）のグリフ）
    uv run hw-genie quests -a <ACCOUNT> --set-default glyph enabled true
    # 対象ヒーロー・グリフ位置・消費素材の上書き
    uv run hw-genie quests -a <ACCOUNT> --set-default glyph heroId 61
    uv run hw-genie quests -a <ACCOUNT> --set-default glyph tier 4
    uv run hw-genie quests -a <ACCOUNT> --set-default glyph items '{"consumable": {"1": 1}}'
    # メモ（可読性専用。例: グリフの内容）
    uv run hw-genie quests -a <ACCOUNT> --set-default glyph note "Martha Magic Defense +10"
    ```
    実行前に対象アカウントの **`clanGetInfo` の `response.stat.activityForRuneAvailable`** を読み、true（今日の分をまだ獲得可能）のときだけ `heroEnchantRune` を 1 回実行します。false（今日は獲得済み）や判定不能（項目欠損・API エラー）では実行しません（不明のままグリフ素材を消費しない）。さらに `serverResetTime` から求めた今日のサイクル開始時刻を境界に、成功時刻 `last_run_at`（内部記録）がサイクル内なら再実行しません（フラグ更新遅延・複数プロセスの近接実行による二重消費の保険）。クエスト `10050`（Earn 1750 Guild Activity points）はエナジー消費でも進むため、グリフ実施の判定には使いません。`quests --execute` / `--dry-run` / `multi quests` / `multi daily` / `multi full` のすべてに組み込まれています（`--dry-run` はフラグ確認の読み取りのみで操作しません。無効時は dry-run に `disabled`、獲得済みなら `already earned today` と表示）。設定値はキーと型を検証します（`enabled` は `true`/`false` のみ、`heroId`/`tier` は整数、`items` は JSON オブジェクト。未知キーや不正値はエラー終了）。

## 表示内容
- カテゴリ別（Daily / Weekly / Guild / Main / Event / Battle Pass / One-time / Unclassified）に、クエスト ID・名前・進捗（progress/target）・報酬・createTime を表示。
- アイコン: `✅` 完了（state=2）、`⏳` 進行中（progress>0）、`⬜` 未着手。
- デイリー（100xx）の名前は `QUEST_MASTER` テーブルで解決（未確定の ID は「(未命名)」）。

## 制限事項
- `quests`（デフォルト表示）は読み取りのみですが、`--execute` は実際にアイテム・リソースを消費する**破壊的操作**です。実行前に `--dry-run` でプランを確認し、取り消せない消費（フラグメント購入・強化等）を行なうことをユーザーに伝えて同意を得てください。

## GUI アイコンの凡例
- 一般表示: `🎁` 報酬受取可能（state=2）、`⏳` 進行中（progress>0）、`⬜` 未着手。※表示上のマークであり、SKILL ヘッダーの ✅/⏳/⬜ 表記と混同しないこと。

## 完了後の報告
表示されたクエスト一覧から、特に**未完了のデイリークエスト**（100xx）を中心に、残りのタスクと進捗をユーザーに報告してください。