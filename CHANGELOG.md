# 変更履歴

## 0.3.1

- 状態遷移図とフローチャートを実装の実際の流れに合わせて修正（承認時は送信を経て閉鎖、否認時は送信せず閉鎖して報告。承認不要の場合は送信を飛ばして閉鎖）
- 設定サンプル（examples/config.example.yaml）を、ローダが実際に読み込めるキーだけで書き直し
- requirements.txt を実測済みの版で固定（langgraph==1.3.1、langgraph-checkpoint-sqlite==3.1.3、未宣言だった PyYAML==6.0.4 を追加）
- requirements-dev.txt を追加（既定の高速チェックが使う pytest==9.2.0）

## 0.3.0

- 英語をデフォルト化: README.md を英語版とし、日本語版は README.ja.md へ。README.en.md は廃止
- docs 5本の英語版（docs/*.en.md）を追加し、日英で見出し構成を一致させた
- README にバッジ、クイックスタート、Contributing へのリンクを追加
- CI（GitHub Actions: selftest と minimal_run の実行）を追加
- CONTRIBUTING.md / CONTRIBUTING.ja.md と CHANGELOG.en.md を追加
- requirements.txt に langgraph-checkpoint-sqlite を追加（参照実装が使うチェックポイント保存のため。クイックスタートとCIがこのファイルだけで通るようになった）

## 0.2.0

- 参照実装を追加: 実物のオーケストレーター実装（約10,200行）を母集団に、機構を保ったまま一般化した12モジュールを `src/` に収録。環境固有の値は全て設定へ分離し、席はインターフェース＋モック実装にした
- 実行例を追加: `examples/selftest.py`（プロトコル水準のチェック）と `examples/minimal_run.py`（モック席で単位が1周する実行例）
- README（日英）を一般的なOSSの構成に書き直し: 1行ピッチ、特徴6項目、全体像、文書一覧、コード節
- docs 5本の否定形の定義を通常の説明文へ書き換え（内容は不変）

## 0.1.0

初版。マルチエージェントオーケストレーターの設計と運用の型を、文書一式として新規に作成。

- README（日英）: 位置づけ、読み順、用語
- docs/graph-design.md: 状態・段・辺・差し戻し・異議と承認の割り込み・チェックポイントと再開・状態遷移図
- docs/seats-and-roles.md: 役割分担、席アダプタのインターフェース、申し送りと材料要求、成果物の宣言
- docs/self-improvement.md: 発火点、起案の受理条件、証拠つき判定（6動詞）、代謝、接続の完全性
- docs/update-policy.md: 版の固定、差分監査、テレメトリ常時オフ
- docs/operations.md: 死活判定（前進の実測）、費用と資源の計測
- examples/config.example.yaml: 一般化した設定例
