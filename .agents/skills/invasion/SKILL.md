---
name: invasion
description: HW-Genie を使用して Invasion のチャプター1を、Titan / Hero イベントを自動判定し、エンブレム選択・ストールショップ購入・ボス戦まで自動で1セット実行します（単体および multi 対応）。
---
# Invasion (HW-Genie 版)

## 概要
Invasion の対象チャプターを開始状態からクリアまで 1 セット自動実行します。
イベント種別は `invasion_getInfo.fragments` の ID 帯から判定します。判定できない
場合は `shopGetAll` の `invasionFragment*` 報酬（Hero / Titan の別）からフォールバック
判定します。

- **Titan イベント**: フラグメント ID は `4000..4499`（精霊スキル `45xx` は除外）。
- **Hero イベント**: フラグメント ID は `1..999`。

チャプターは `--chapter-id` の明示指定がなければ、`activeChapterId`（なければ
`invasion_getInfo.id` のイベント ID から算出）で自動解決します。どちらからも
解決できない場合はエラー終了するため、`--chapter-id` を明示指定してください。

ボスごとに「エンブレム候補をロールして 1 つ選択 → ストールショップでフラグメントを
購入・不足なら更新 → チームを選んでボス戦 → 次のボス確認」を繰り返します。

- **エンブレム**: `invasion_rollEmblems` で候補があれば先頭の 1 件を
  `invasion_selectEmblem` で選択します。
- **ショップ検出**: `shopGetAll` から `invasionFragment*` の報酬を持つショップを
  動的に選びます（例: Titan `2064`、Hero `9967`）。イベント種別が確定している
  場合は同じ種別のショップを優先し、未確定の場合も Hero / Titan の既知種別
  ショップを Pet / Skill 専用ショップより優先します（Pet / Skill のみのショップは
  他に無い場合のみ選びます）。`shopGet` の失敗は警告を出して戦闘へ継続し、
  `shopRefresh` の失敗は警告を出して更新を打ち切って戦闘へ継続します。
- **Titan ショップ**: 目標チタン（`4054` / `4014` / `4052` / `4051` / `4050`）の
  特定フラグメントを優先し、次にランダム枠、編成内の目標外チタンの特定枠は
  強化可（レベル 7 未満なら購入）です。5 体未満の補充用の特定枠も対象に
  なります。空の報酬や全対象がレベル 7 到達済みの枠は購入しません。
  購入で `NotEnough` が返った場合は残コイン 0 として購入を終了し、それ以外の
  `shopBuy` 失敗は即失敗します（後続のボス戦へ進みません）。
- **Hero ショップ**: 5 体未満でも所持済みヒーローの強化枠を購入対象にし、
  所持済みは `power × 獲得レベル`、未所持は編成候補になるヒーローを
  `power × amount` で評価して高い順に買います（低レベル5体より最大強化1体が
  強い場合を許容）。所持済みヒーローは編成内または編成最弱より高 power の
  場合に強化し、レベル7到達済みは対象外です。5 体を揃えられない場合は
  `--farm` が章を再エントリーして立て直します。
  ユニットのフラグメントは最大レベル 7 まで強化でき、更新（`shopRefresh`）は
  3 コイン消費します。買えるめぼしい枠が無いときのみ更新し、1 回のショップ処理
  あたり最大 3 回です（同じボスへの敗北リトライ時は別のショップ処理として再度
  更新できます）。
- **チーム**: 所持フラグメントから 5 体を選びます。Titan は目標順に 5 体を選び、
  残りをフラグメントレベル降順・ID 昇順で補完します。Hero は `heroGetAll.power` の
  降順（同率はフラグメントレベル降順・ID 昇順）で上位 5 体を選びます。
  5 体に満たない場合は失敗します。
- **バトル開始引数**: Titan は精霊引数（first: `distortion`、second: `fire`、
  スキルは空）を送ります。Hero は `heroes` / `favor` のみを送り、精霊引数は付けません。
- **バトル結果**: bridge が job queue stall / timeout を返した場合は、可視ゲームタブを
  維持するよう警告しつつ 10 秒待って最大 2 回再計算します。
  `invasion_bossEnd` の `progress` はサーバーが再シミュレーションする
  ため、固定値は送らず選択したゲームエンジン（`hybrid`: Dev userscript ブリッジ /
  `playwright`）で計算します。
  ブリッジジョブにはイベント種別に応じた `configGetter` を渡します
  （Titan: `get_invasionTitan`、Hero: `get_invasion`）。固定 `progress` を送ると
  現行サーバーでは `invalidBattle` で拒否されます。ゲームエンジンが両側の heroes が
  空の progress（bridge のダミー結果など）を返した場合は `invasion_bossEnd` を送らず
  失敗にします（全滅敗北では生き残った側の heroes が入るため送信対象です）。
- **章切り替え**: `activeChapterId` が対象と違う場合だけ `invasion_setActiveChapter`
  を送ります。進行中の同一章は再開し、全ボス撃破済みなら何も変更せず完了扱いにします。
- **最終ボス手前の停止**: `--stop-before-last` は最後のボスに挑戦せず停止します。
  `--surrender-before-last` は停止後に `invasion_resetChapter` を送って章を
  サレンダーします。
- **周回（`--farm`）**: 章完了・ライフ切れ・同じボスへの連続敗北（3回）・
  編成不能・最終ボス手前停止/サレンダーで 1 周回を終了し、まだ目標勝利数に達して
  いなければ `invasion_setActiveChapter` で章を再エントリーして進行をリセット＆
  ライフを回復し、次の周回へ進みます。
  `--max-wins N` はこの実行で追加する勝利数です。省略時は `questGetAll` から
  イベント勝利数クエストの現在 progress を読み、必要勝利数 59 までの残り回数を
  自動目標にします（例: 32/59 なら 27 勝）。`questGetAll` が成功してイベント系
  クエストが 0 件の場合、または勝利数クエスト群が既に受取済みで残っていない場合は
  クエスト完了（残り 0）として何も実行しません。`invasion_getInfo` / `questGetAll`
  の取得・パース失敗、イベント ID 不明などで quest progress を判定できない場合のみ
  59 勝にフォールバックします（イベント未開催はフォールバックせずエラー終了）。
  `--farm` を付けない通常実行は 1 周のみです。`--farm --dry-run` は現状と
  再エントリー予定を表示し、再エントリー不要な場合は通常の dry-run と同じ
  状態・ショップ・チーム計画を表示します。
- **速度調整**: サーバーは短時間に連続して Invasion を完了すると
  `NotAvailable`（"abnormal speed of completing invasion"）で拒否します。
  `--battle-delay SECONDS`（既定 30 秒）で各 `invasion_bossEnd` の前に待機します。
  速度検知時は 120 秒待って同じ結果を最大 2 回再送し、`--farm` ではさらに
  同じ章のまま待機・ディレイ増加（現在値に +15 秒、90 秒を上限に引き上げ、
  90 秒超の既存値は下げない）して最大 2 回再試行します。`--farm` の外側再試行
  では内側の再送を行わないため、合計試行・
  待機は上限（120 秒待ち最大 2 回再送 + 同じ章の再試行最大 2 回）を超えません。
  それでも拒否される場合は待機して再実行するよう案内して停止します。
- **未エントリーの開催中イベント**: `invasion_getInfo` はイベント開催中でも
  チャプター未エントリーだと `activeChapterId=0` / `actions=[]` / `fragments={}`
  を返します。`id` が残っていれば開催中と判定し、`--farm` や章切り替えで
  `invasion_setActiveChapter` を送って開始します。
- **`--dry-run`**: `invasion_getInfo` / `shopGetAll` / `inventoryGet` / `shopGet`
  （Hero では `heroGetAll` も、`--farm` の目標取得時は `questGetAll` も）の
  読み取りのみ。章切り替え・エンブレム・購入・更新・ボス開始/終了・リセットは
  送りません。単体実行では非 dry-run と同じ優先順位で 1) 完了済み
  （`already_complete`）を種別不明・`shopGetAll` 不要で完了済み表示、2) ライフ 0 を
  「no lives left」で失敗、3) `activeChapterId` が対象チャプターと異なる場合を
  「would set active chapter」で早期終了、の順に判定し、同一章・ライフあり・
  未完了の場合のみ種別判定・`shopGetAll`・ヘッダーとショップ/チーム計画を表示
  します。旧チャプターの状態を対象章の計画として扱いません。
- **バトルエンジン**: 既定は `--engine hybrid`（auth-server の `/toe/*` キュー経由で
  Dev userscript が計算）。`--engine playwright` も選択できますが、ゲームページの
  読み込みには別途 Playwright 環境が必要です。`hybrid` の実行には auth-server と
  **少なくとも1つの可視エンジンタブ**（Dev userscript 1.0.40 以降）が必要です。
  可視タブは account 無しフォールバック経由で他アカウントの sim ジョブも計算できます。

## ワークフロー
> **Tip**: 先に `uv run hw-genie auth --list` でアカウント別名を確認してください。
> 複数アカウントで `hybrid` を使う場合、**少なくとも1つのゲームタブを可視状態**にします（非表示タブは job を claim しません）。可視のエンジンタブは account 無しフォールバック経由で他アカウントの sim ジョブも計算できます。

1. 現況確認（読み取りのみ。イベント種別・ボス・フラグメント・チーム・コイン・ショップ計画を表示）:
   ```bash
   uv run hw-genie invasion -a Alice --dry-run
   ```
2. 実行（1 セット）:
   ```bash
   uv run hw-genie invasion -a Alice
   ```
3. 最終ボス手前で停止 / サレンダー:
   ```bash
   uv run hw-genie invasion -a Alice --stop-before-last
   uv run hw-genie invasion -a Alice --surrender-before-last
   ```
4. 勝利数まで周回:
   ```bash
   uv run hw-genie invasion -a Alice --farm
   uv run hw-genie invasion -a Alice --farm --max-wins 53 --stop-before-last
   ```
5. 全アカウント一括:
   ```bash
   uv run hw-genie multi invasion --dry-run
   uv run hw-genie multi invasion --parallel 2
   uv run hw-genie multi invasion --farm --max-wins 59
   ```

## 引数
| コマンド | 引数 | 既定 | 説明 |
|---|---|---|---|
| `invasion` / `multi invasion` | `--dry-run` | off | 読み取りのみ（章切り替え・購入・戦闘・リセットなし） |
| `invasion` / `multi invasion` | `--chapter-id N` | 自動 | 対象チャプター ID（正の整数）。未指定時は進行中チャプター / イベント ID から解決し、解決できなければエラー終了（明示指定が必要） |
| `invasion` / `multi invasion` | `--stop-before-last` | off | 最後のボスに挑戦せず停止 |
| `invasion` / `multi invasion` | `--surrender-before-last` | off | 最後のボス手前で停止し `invasion_resetChapter` を送る |
| `invasion` / `multi invasion` | `--farm` | off | 章完了・ライフ切れ・同一ボス3連敗・編成不能・停止/サレンダー後に章を再エントリーして目標勝利数まで周回（クエスト完了なら即終了、判定不能時のみ59） |
| `invasion` / `multi invasion` | `--max-wins N` | クエスト残り勝利数（判定不能時のみ59） | `--farm` で追加する勝利数（`--farm` 必須、正の整数） |
| `invasion` / `multi invasion` | `--battle-delay SECONDS` | 30 | 各 `invasion_bossEnd` 前の待機秒数（速度検知対策、0 で無効） |
| `invasion` / `multi invasion` | `--engine hybrid\|playwright` | `hybrid` | ボス戦 progress を計算するゲームエンジン |
| `invasion` / `multi invasion` | `--auth-server-url URL` | `http://127.0.0.1:8765` | `hybrid` の auth-server URL |
| `multi invasion` | accounts（位置引数） / `--parallel N` / `--debug` / `--quiet` | | 対象アカウントと並列数。`--dry-run` は逐次実行 |

## 出力と終了コード
- 各ボスで選択エンブレム、購入枠と残りコイン、更新回数、`bossStart`/`bossEnd` の結果、
  撃破数を表示します。完了時は `Invasion chapter <id> complete.` を表示します。
- 終了コード: 全ボス撃破（または既に全ボス撃破済み）、正常な `--dry-run`、最終ボス
  手前の正常停止は exit 0。読み取り失敗（`invasion_getInfo` / `shopGetAll` /
  `inventoryGet` / `heroGetAll` など）、チャプター ID 解決失敗（`--chapter-id`
  未指定）、章切り替え失敗、`shopBuy` の `NotEnough` 以外の失敗、`invasion_bossStart`
  失敗、エンジン計算失敗、両側空 progress、`invasion_bossEnd` のエラー（`invalidBattle`
  など）、`invasion_resetChapter` 失敗、ライフ切れ、5 体未満で編成不能（通常実行の
  み。dry-run は計画表示として exit 0）、イベント未開催は exit 1（`multi` では該当
  アカウントを失敗として集計）。`--dry-run` でもライフ 0・イベント未開催・チャプター
  ID 解決失敗・種別判定不能・`shopGetAll` 失敗・`inventoryGet` 失敗・`heroGetAll`
  失敗は exit 1 です。単体 `invasion --dry-run` は非 dry-run と同じ順で判定し、
  1) 完了済み（`already_complete`）は種別不明・`shopGetAll` 不要で完了済み表示し
  exit 0（`invasion_getInfo` のみ）、2) ライフ 0 は章不一致より前に「no lives left」
  で exit 1、3) `activeChapterId` が対象チャプターと異なる場合は「would set active
  chapter」で早期終了し、旧チャプターの状態を表示せず exit 0、4) 同一章・ライフ
  あり・未完了の場合のみ種別判定・`shopGetAll`・ヘッダー/計画表示を行います
  （種別判定不能・`shopGetAll` 失敗・`inventoryGet` 失敗・`heroGetAll` 失敗は
  exit 1）。`--farm --dry-run` で章の再エントリー予定を表示する早期終了（ライフ 0・
  別チャプター・完了済みを含む）は計画表示として exit 0 です（ライフ 0 の Note は
  `lives exhausted` のまま）。認証エラーは `HWAuthError` として上位で処理されます。
  例外として、`shopGet` 失敗と `shopRefresh` 失敗は警告のみで戦闘へ継続し、`shopBuy`
  の `NotEnough` は残コイン 0 で購入終了して戦闘へ継続します（いずれも失敗にしません。
  dry-run の `shopGet` 失敗も同じく警告継続です）。
- 敗北シミュレーション（`win: false`）はその結果を送信して同じボスへ再挑戦します。
  ライフが尽きた場合は通常実行では失敗で停止します。`--farm` ではライフ切れ・章完了・
  停止/サレンダーを周回の区切りとして再エントリーし、目標勝利数に達するか致命的エラー
  （`invalidBattle` / `shopBuy` 失敗など）・連続 0 勝・周回上限で停止します。`multi` の
  サマリーは `Account | 🏆 Wins | 🛒 Buys | 🔄 Refresh | ℹ️ Note` で、失敗は表下の一覧と
  exit code に反映されます。最終ボス手前停止は Note に `stopped before last` /
  `surrendered before last`、目標達成時は `farm <wins>/<target> wins in <cycles> cycle(s)`
  を表示します。協調キャンセル（Ctrl+C）は追加の状態変更 RPC を送らず中断し、
  `interrupted` 表示・`multi` の `⏸ Interrupted` 扱い・`run_logs` の `interrupted` フラグ
  になり、部分的な wins / buys / cycles は保持されます（実エラーが無ければ失敗では
  ありません）。

## 制限事項
- ボス戦はゲームエンジンによる正確な `progress` が必要です。**Invasion 自動化と Dev userscript は開発中・実験的**です。通常版 userscript は
  auth capture のみで bridge（trap / `/toe/next` polling / エンジン計算）を実行しないため、
  `--engine hybrid` の実戦には Dev 版が必須です。Dev 版は HW Goodwin / HWH など他ユーザースクリプトと干渉し、それらの機能を壊すリスクがあるため、Invasion 実行時のみ有効化し、終了後は無効化して通常版に戻してください。現行の `configGetter` 対応 Dev userscript
  （1.0.40 以降）でゲーム更新により設定 getter / ordinal の解決に失敗した場合、bridge は
  計算不能として空 progress のダミー結果を返し、CLI は `invasion_bossEnd` を送らず
  空 progress（`empty progress`）として失敗します。一方、古い Dev 版が誤った config getter
  で計算した progress を送る場合は、サーバーが `invalidBattle` で拒否します。
  `bash src/userscripts/build.sh --dev` で Dev 版をビルドし、上書きインストールして
  ゲームタブをリロードしてください。`--dry-run` や状態取得は CLI が直接 API を読むため
  通常版でも動作します。
- Titan ストールのバトル設定 getter は `get_invasionTitan`、Hero ストールは
  `get_invasion` です。`configGetter` 対応の Dev userscript（1.0.40 以降）を
  インストールしてください。
- ショップの購入・更新はストールコインの範囲で行われ、強化対象が全部レベル 7 に
  達するか、コインが不足するか、1 回のショップ処理あたり 3 回の更新上限に達するか、
  購入可能な対象枠が無くなると停止します。
- `invasion` / `multi invasion` を `--engine hybrid` で実行する場合（単体・`--farm`・
  複数アカウントのすべて）、**少なくとも1つのアカウントのゲームタブを可視状態**
  （最小化・非表示にしない）に保ちます。可視のエンジンタブは自アカウントの
  `/toe/next?account=<id>` が 204 のとき account 無し `/toe/next` にフォールバックし、
  auth-server は `claimed_by == ""` の sim ジョブを返して他アカウント名義の結果送信も
  受理するため、他アカウントの sim ジョブも計算できます。非表示タブは
  `document.hidden` のため claim しません。`--engine live` の ToE 実戦のみアカウント
  ごとの可視タブが必要です。
- 実在のプレイヤー名・アカウント名はコード・ドキュメント・テストに書かないでください
  （例は `Alice` / `Bob`）。
- 詳細: [docs/api/INVASION_API.md](../../../docs/api/INVASION_API.md)

## 実装
- ロジック: `src/python/hw_genie/commands/invasion.py`
- バトルエンジン: `src/python/hw_genie/battle/engine.py`
  （`config_getter` / `get_invasionTitan` / `get_invasion`）、
  `src/userscripts/toe-bridge.ts`（`battleConfigFor` と `configGetter` 上書き）
- multi: `runner.invasion_routine` / `runner.summarize_invasion`
