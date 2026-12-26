---
layout: page
title: HW-Genie
description: Hero Wars のプレイを強力にサポートする AI エージェント対応の自動化ツールキット
---

**HW-Genie** は、Hero Wars のプレイを強力にサポートする AI エージェント対応の自動化ツールキットです。
Python による高速な API 自動化 (CLI) と、ブラウザ画面での利便性を高めるユーザースクリプト (Userscript) を統合したハイブリッドな構成を採用しています。

主な機能は**デイリールーチンの自動実行（レイド＋ショッピング）**・**アイテム収集レイド**・**ヒーローソウルの一括購入**・**複数アカウントの一括実行（モードに応じた並列／逐次）**などです。詳細な仕様・セットアップ手順はリポジトリの [README](https://github.com/{{ site.github_username }}/{{ site.title }}) をご覧ください。

---

## ドキュメント

| カテゴリ | 内容 |
| :--- | :--- |
| [API ドキュメント](./api/INDEX.html) | Hero Wars RPC API のメソッド一覧と仕様 |
| [DB スキーマ](./db/schema.html) | データベース構成と各テーブルの説明 |
| [アーキテクチャ](./architecture.html) | モジュール責務と依存方向（CLI → runner → commands → API） |
| [CLI リファレンス](./cli.html) | コマンドと引数（argparse から自動生成） |
| [README](https://github.com/{{ site.github_username }}/{{ site.title }}) | インストール・セットアップ・使い方の完全版 |

## 免責事項

HW-Genie は **非公式** の自動化ツールであり、Hero Wars の開発・運営元（Nexters 等）とは一切関係ありません。ゲームの利用規約に反する可能性があるため、**自己責任** でご利用ください。本ツールの使用により生じたいかなる損害・不利益についても、作者は責任を負いません。

## ライセンス

[MIT License](https://github.com/{{ site.github_username }}/{{ site.title }}/blob/main/LICENSE)

---

## 💜 Support the Project

HW-Genie の開発を応援していただける方は、[Support](./support.html) ページをご覧ください。

<div align="center">
  <a href="{{ site.sponsor_url }}" target="_blank" rel="noopener">
    <img src="https://img.shields.io/badge/Sponsor-HW--Genie-ea4aaa.svg?style=for-the-badge&logo=github" alt="Sponsor HW-Genie">
  </a>
</div>
