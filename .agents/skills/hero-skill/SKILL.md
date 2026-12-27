---
name: hero-skill
description: HW-Genie を使用して、余っているヒーロースキルポイントを未 MAX のヒーロースキルへ自動配分します。ポイント購入は一切行わず、`skill status` で残量確認、`skill up` / `multi skill-up` で `heroUpgradeSkill` を実行します。
---
# Hero Skill Up (HW-Genie 版)

## 概要
`userGetInfo` の `refillable` id=2（スキルポイント、自然回復上限 20、5 分で 1 回復）を
読み取り、`heroGetAll` の未 MAX スキルへ残りポイントを自動で振ります。
API が 20 を超える残量を報告した場合も、非負の報告値としてそのまま消費します
（切り捨て・購入は行いません）。

- **ポイント購入は一切行いません**。書き込み RPC は `heroUpgradeSkill` のみ送信します。
- スキルの上限はヒーローの `level`。未 MAX かつ解放済み（`color` が tier 1〜4 に対して
  `1, 2, 4, 7` 以上）のスキルだけが対象です。アセンションスキル（`8xxx`）は対象外です。
- `heroGetAll.skills` の通常スキル（`8xxx` 未満）がちょうど 4 件あることを必須とし、
  レスポンス順に tier 1〜4 へ対応付けます。4 件でない等の想定外形は読み取り失敗
  （fail closed、exit 1）にします。
- 配分順は「現在レベルが低い順 → heroId → tier」。対象スキルが複数ある場合の優先順位は
  これで固定です（どのスキルでもよい指定に対する既定）。
- 1 レベル = `heroUpgradeSkill` 1 コール（1 回ずつ順次送信、`max_retries=0`）。最初の
  エラー・認証切れ・transport 失敗で即停止します。
- 実行後に `userGetInfo` + `heroGetAll` を読み直し、実測のスキルレベル変化を RPC 成功
  回数と照合します。一致しない場合はエラーとして報告します。ポイント減・ゴールド消費も
  実測値を報告します。
- 状態は DB に持ちません（毎回サーバーから読み直します）。

## ワークフロー
> **Tip**: 先に `uv run hw-genie auth --list` でアカウント別名を確認してください。

1. 現況確認（読み取りのみ。残りポイント、未 MAX スキル、実行計画を表示）:
   ```bash
   uv run hw-genie skill status -a Alice
   uv run hw-genie skill status -a Alice --raw   # パース済み JSON を出力
   ```
2. 予行 → 本実行（資源消費のためまず `--dry-run`）:
   ```bash
   uv run hw-genie skill up -a Alice --dry-run
   uv run hw-genie skill up -a Alice --limit 1 --yes   # まず 1 レベルだけ試す
   uv run hw-genie skill up -a Alice --yes             # 残りポイントをすべて振る
   ```
   `--dry-run` は状態読み取り（`userGetInfo` + `heroGetAll` の 1 リクエスト）のみで、
   `heroUpgradeSkill` は送りません。`--yes` なしの本実行は確認プロンプトを出し、
   標準入力が読めない環境（パイプ・cron）では実行せず終了します。
3. 全アカウント一括（`multi` は非対話なので **`--yes` 必須**。dry-run は逐次実行）:
   ```bash
   uv run hw-genie multi skill-up --dry-run
   uv run hw-genie multi skill-up --yes --parallel 2
   ```
4. 継続実行（アカウントごとに周回し、既定 10 分間隔）:
   ```bash
   uv run hw-genie multi skill-up Alice --yes --watch
   uv run hw-genie multi skill-up --yes --watch --interval 10 --max-runs 12
   uv run hw-genie multi skill-up Alice --yes --watch --limit 1
   ```
   `--watch` は各アカウントのワーカー内で周回し、周回のたびに保存済みセッションを
   再読み込みして `x-auth-token` のローテーションに追従します。終了条件は次のいずれかです。
   - 解放済みの未 MAX スキルがなくなった（`nothing left to upgrade`）
   - `--max-runs` 到達（`max runs reached (N)`）
   - 認証切れ（`session expired`。再試行・再認証ループはせず、そのアカウントの watch を終了）
   - Ctrl+C によるキャンセル（`cancelled`）

   `--interval` は分単位で 1 以上（既定 10）、`--max-runs` は 1 以上（既定は無制限）。
   これらは `--watch` と併用必須で、`--dry-run` とは併用できません（exit 2）。
   認証切れ以外の読み取り/RPC 失敗はその周回の失敗として記録し、次の周回へ継続します
   （失敗は最終サマリーの `❌ Failed` / `ℹ️ Note` と exit 1 に反映されます）。
   周回前のセッション更新で `HWAuthError` が出た場合は認証切れ（`session expired`）として
   即終了（exit 0）、それ以外の例外はその周回の失敗として記録して次周回へ継続します。
   複数アカウントの watch で Ctrl+C を 1 回押した場合は協調的キャンセル（`cancelled`）となり、
   実行中ワーカーは部分結果を返して完了し、未着手だったアカウントは失敗に数えず exit 0 です。

## 引数
| コマンド | 引数 | 既定 | 説明 |
|---|---|---|---|
| `skill status` | `--raw` / `--json` | off | パース済みスキル状態を JSON で出力（読み取りのみ） |
| `skill up` | `--limit N` | 無制限 | この実行で消費するスキルポイント（＝上げるレベル数）を N に制限 |
| `skill up` | `--dry-run` | off | 計画表示のみ（`heroUpgradeSkill` は送らない） |
| `skill up` | `--yes` | off | y/N 確認をスキップ |
| `multi skill-up` | `--limit` / `--parallel` / `--dry-run` / `--yes` | | 全アカウント対象。書き込みモードは `--yes` なしで exit 2 |
| `multi skill-up` | `--watch` | off | アカウントごとに周回する継続実行。`--yes` 必須、`--dry-run` と併用不可 |
| `multi skill-up` | `--interval MINUTES` | 10 | `--watch` の周回間隔（分、1 以上）。スキルポイント回復の 5 分/1 に合わせた既定値 |
| `multi skill-up` | `--max-runs N` | 無制限 | `--watch` で 1 アカウントが実行する最大周回数（1 以上） |

## 出力と終了コード
- `status`: 残りポイント `N/20`（20 超の報告値は `N (natural cap 20)`）、ゴールド、
  未 MAX スキル数・不足レベル合計、今回の計画（何レベル・何スキル・何ヒーローに振るか）、
  未 MAX スキル一覧（配分順）を表示します。
- `up`: ヘッダーに実行前ポイント・ゴールド、`plan:` 行と対象一覧を表示。実行後は
  `skill up done: N level(s) on S skill(s) / H hero(es), skill points A -> B, gold spent C (balance D)`
  を表示します。N / S / H は最終再読の実測値（最終再読に失敗した場合は RPC 成功ベース
  の件数）、ポイント・ゴールドは実測値で、不明なら `?` を表示します。書き込みが途中で
  止まった場合は `Stopped early: ...`、全書き込み完了後の実測照合が不一致なら
  `Verification failed: ...` を表示します（照合不一致は早期停止ではありません）。
  最終再読失敗時は警告を出します。実測のスキル変化が RPC 成功回数と一致しない場合は
  `measured skill changes mismatch` をエラーとして報告します。
- 単発の `skill up` では、書き込み中の認証切れは最終再読を行わず部分結果（適用済みレベル数
  `partial: X/Y` を含む）を表示してから失敗にします。最終再読の認証切れも部分結果を表示してから
  失敗（exit 1）にします。最終再読の `SkillReadError`（非認証の状態読み取り失敗）は
  after 値を `?` として表示する部分結果を返しますが、単発の失敗判定（`is_failure`）には
  含めず exit 0 とし、watch の場合は周回失敗（exit 1 対象）にします。最終再読の予期せぬ例外
  （`RuntimeError` 等）は単発では例外がそのまま送出され失敗扱いになります。
- 終了コード:
  - **0**: 計画どおり完了、または実行対象なし（解放済みの未 MAX スキルなし / 残りポイント 0 /
    `--dry-run` の計画表示）。対象なしは失敗ではありません。`--watch` では正常終了
    （`nothing left to upgrade` / `max runs reached (N)` / `cancelled` / `session expired`）も
    認証切れ以外の失敗がなければ 0 です。
  - **1**: 読み取り失敗、RPC 失敗、実測の照合不一致、確認キャンセル（`skipped by user`）、
    単発の `skill up` の認証切れ。`--watch` では認証切れ以外の失敗が 1 件でも残った場合。
  - **2**: `--limit < 1`、`--interval < 1`、`--max-runs < 1`、`--watch` と `--dry-run`
    の併用、`--watch` なしの `--interval` / `--max-runs`、`multi skill-up` の
    書き込みモードで `--yes` なし。
- `--watch` の認証切れ（`session expired`）は再試行せず終了し、認証切れ自体は失敗件数に
  数えないため exit 0 です（その周回で既に発生した認証切れ以外の書き込み失敗は保持され、
  1 件でも残れば exit 1 になります）。watch 全体の `✅ Done` は周回の合計レベル数、
  `🔮 Points` / `🧩 Deficit` は最初に状態を読めた周回の実行前と最後に確定・推定した実行後です。
  書き込み後の最終再読を実行して失敗した場合は実行後が `?` になり、認証切れ以外の再読失敗は
  その周回の失敗（`error` 記録）として終了コード 1 の対象になります（`SkillReadError` 以外の
  予期せぬ例外も周回の失敗として確定済みの部分結果を保持して記録し、次周回へ継続します）。
  同一周回で書き込みエラーと最終再読失敗が両方発生した場合は、後に発生した最終再読失敗
  （`final state read failed: ...`）が `result.error`（`run_logs` の `error`）と `ℹ️ Note` 列
  （`result.details` の最後）の両方に反映され、書き込みエラーの理由も `result.details` と
  `❌ Failed` 件数に残ります。
  書き込み中の認証切れで最終再読をスキップした場合は、確定した RPC 成功レベル数から
  `Points` / `Deficit` の実行後を「周回開始時の値 − 確定レベル数」で推定して反映します。
  ゴールドは確定レベル数で分け、0 レベルなら書き込みが発生していないため前周回までの確定した
  残高・累計消費ゴールドを維持します。1 レベル以上成功している場合はレベル単価を再読なしで
  確定できないため残高・累計消費ゴールドをともに `?`（`None`）とし、累計消費ゴールド
  （`💰 Gold` 列）はその後の周回が成功しても `?` のままです（残高は後続の周回で実測できれば
  更新されます）。書き込み途中のキャンセルは失敗に数えず、適用済みの部分結果を保持して
  `cancelled` で終了します。
- **ポイントの購入はしません**。残りポイントが 0 なら何も送りません。ゴールド不足など
  RPC がエラーを返した場合は即停止して部分結果を報告します（ヒーローや tier を
  変えて自動継続はしません）。20 は自然回復上限で、20 を超える報告値もそのまま
  消費対象にします。

## multi サマリー
`multi skill-up` は `Account | ✅ Done | 🧩 Deficit | 🔮 Points | 💰 Gold | ❌ Failed | ℹ️ Note` の列の表を出力します。

| 列 | 内容 |
|---|---|
| `Account` | アカウント別名 |
| `✅ Done` | 上げたレベル数（dry-run は計画値） |
| `🧩 Deficit` | 未 MAX スキルをすべて MAX にするための残り必要レベル合計（未解放 tier も含む。アセンションスキルは含まない）を実行前 -> 実行後で表示（dry-run は実行前 -> 計画後。不明なら `?`） |
| `🔮 Points` | 実行前 -> 実行後（dry-run は実行前 -> 計画上の残り）。`skill status` と同じ `N/20` 形式（20 超は `N (natural cap 20)`）、不明なら `?` |
| `💰 Gold` | 実測消費ゴールド（不明なら `?`、dry-run は `-`） |
| `❌ Failed` | 失敗した RPC 件数（`result.failed`） |
| `ℹ️ Note` | 最後の失敗理由（`result.details` の最後、なければ `result.error`、なければ `result.stop_reason`（watch の終了理由）、なければ `result.summary`。成功・dry-run の `result.summary` はライブラリのヒーロー名・スキル名を解決し、未登録は ID 表記）。いずれもなければ `-`。32 表示桁で切り詰め、切り詰めた場合は表の下に全文を表示 |

`🧩 Deficit` の未 MAX スキルは通常 4 スキル（tier 1〜4）で、未解放 tier も
`ヒーロー level - 現在レベル` を不足分として数えます。そのため `skill status` の
`total levels needed`（今すぐ振れる解放済みスキルのみ）より大きくなります。

`Account` と `✅ Done` の列は状態で色分けします。

| 状態 | 色 | 条件 |
|---|---|---|
| 成功 | 緑 | 失敗なし（`is_failure` が偽） |
| 部分成功 | 黄 | 失敗はあるが 1 レベル以上上がった（`is_failure` かつ `upgrades > 0`） |
| 失敗 | 赤 | 失敗し、レベルは上がっていない（`is_failure` かつ `upgrades == 0`） |

- dry-run: `✅ Done` は計画値、`🧩 Deficit` は実行前 -> 計画後、`🔮 Points` は
  実行前 -> 計画上の残り、`💰 Gold` は `-` です。
- 本実行: `✅ Done` は最終再読の実測値（最終再読に失敗した場合は RPC 成功ベース）、
  `🧩 Deficit` / `🔮 Points` は実行前 -> 実行後（不明・最終再読失敗は `?`）、
  `💰 Gold` は実測消費（不明は `?`）です。
- `❌ Failed` 列はそのアカウントの失敗 RPC 件数（`result.failed`）です。一方、表の下の
  失敗アカウント一覧・失敗件数は `result.error` / `result.failed` / 例外で判定した
  アカウント数です。状態読み取り失敗、キャンセル（`skipped by user`）、実測照合の不一致は
  RPC 失敗が 0 件でも `result.error` を持つため、`❌ Failed` 列は `0` のまま失敗
  アカウントとして数えられます。`run_logs` のアカウント別 `ok` / `error` も同じ判定で
  記録します。

## 制限事項
- スキル上限はヒーローの `level` です（実測: level 130 で 4 スキルとも 130 上限）。
- `heroGetAll.skills` の通常スキル（`8xxx` 未満）がちょうど 4 件であることを必須とし、
  レスポンス順を tier 1〜4 として扱います。`8xxx` のアセンションスキルは無視します。
  通常スキルが 4 件でない・`skills` が辞書でない・レベルが数値でない等の想定外形は
  MAX 済みと誤認せず読み取り失敗（exit 1）にします（fail closed）。
- 並び順は「低レベル優先」です。高レベルのスキルを優先したい場合は、そのスキルだけ
  手動で上げるか、低レベル側の不足を解消してから再実行してください。
- 1 レベルごとに 1 リクエストを送るため、`--limit` なしでも通常は最大 20 リクエスト
  程度です（20 超の報告値がある場合はその残量分）。レート制限は既存の
  `HWClient.sleep()` に従います。
- スキル ID と tier の対応はレスポンス順に依存します。将来この順序が変わった場合は
  `docs/api/UNIT_API.md` を更新し、ここを再検証してください。

## 実装
- ロジック: `src/python/hw_genie/commands/hero_skill.py`
- 書き込み RPC: `ApiAction.HERO_UPGRADE_SKILL`（`heroUpgradeSkill`）のみ
- multi: `runner.skill_up_routine` / `runner.skill_up_watch_routine` / `runner.summarize_skill`（結果は `run_logs` に保存）
- 継続実行: `commands.hero_skill.run_skill_up_watch`（周回・終了判定・集計）
- API 仕様: `docs/api/UNIT_API.md`（`heroGetAll` / `heroUpgradeSkill`）、
  `docs/api/USER_API.md`（`refillable` id=2）

## 完了後の報告
実行レベル数・対象スキル/ヒーロー数・実行前後のスキルポイント・消費ゴールド・残高を
報告し、途中停止や RPC 失敗、実測照合の不一致があれば理由とヒーロー/スキル種別を明記
してください。実在アカウント名は報告に含めず、`Alice` 等のプレースホルダを使ってください。
