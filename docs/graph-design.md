# グラフと状態の設計

## 状態の持ち方

グラフの状態（`V5State`）が運ぶのは、識別子・ハッシュ・カウンタ・短い参照だけです。本文（計画、成果物、検証結果）は成果物ストアにファイルとして置かれ、状態はその参照（パス、SHA-256、バイト数、種別）だけを持ちます。参照は読み戻しのたびにハッシュで再検証されるため、状態の要約を信じる必要がありません。ストアのパスは単位のディレクトリの内側に封じ込められ、外へ出るパスは拒否されます。

単位ごとに状態の置き場が分かれます: `units/<unit-id>/` の下にチェックポイント、成果物、作業ディレクトリ、`status.json`（状態の写し）、`pending-decision.json`（保留中の判断の写し）、`stop_report.json`（停止時）、`result.json`（閉鎖時）が置かれます。状態ルート直下には `events.jsonl`（全単位のイベントログ）が append-only で置かれます。

## 契約と受付

注文は JSON オブジェクトです: `unit_id`（省略可）、`request_text`、`goal`、`acceptance_criteria`、`constraints`、`allowed_paths`、`work_kind`、`size`、`budget`、`approvals_required`。

受付（`intake`）は注文を正規化し、契約として凍結します。凍結とは、契約を canonical な JSON にして SHA-256 を取ることです。開始前にハッシュを再検証し、一致しなければ単位は `contract_hash_mismatch` を理由に一時停止します。`goal` や `acceptance_criteria` が欠けている注文は開始されず、不足している欄への質問（`NeedInput`）が返ります。

`work_kind` と `size` は、主人が構造化された値として渡せば検証のうえそのまま使われ、無ければ決定的な分類（[席と役割](seats-and-roles.md#分類はテンプレート選択であってモデル選択ではない)）で選ばれます。`budget` のキーは固定の集合（`max_tokens`、`max_seat_calls`、`max_wall_seconds`、`max_artifact_bytes`、`max_rounds`、`max_issue_attempts`、`no_progress_limit`）だけで、未知のキーは拒否されます。

## 段構成とテンプレート

段の並びは仕事の種別で決まるテンプレートです。

- 調査（`investigation`）: 計画 → 調査質問（並列）→ 統合 → 検証
- 実装・レビュー・運用・文書（それ以外）: 計画 → 作業パッケージ（並列）→ 検証
- 小さい実装（`size=small`）は計画の段を飛ばし、契約から直接1つの作業パッケージを作ります

計画の段は計画文書と `responsibility.json`（作業パッケージごとの書き込み範囲と、成果物が触ってよいパスの宣言）を書きます。作業パッケージは正規化され、宣言された書き込み範囲が重なるパッケージは、実行前に1つへ統合されます（並列の書き込みが衝突しないための決定的な処理です）。検証に落ちた後のラウンドでは、計画は前回の計画と未解決の課題を材料として受け取ります。

## 検証と課題台帳

検証者の席は、成果物の参照と凍結された受け入れ条件だけを受け取り、構造化された JSON（`result` と、理由と対象を持つ `findings` の列）を返します。検証席の返信が構造化されていなかったり、席自体が失敗したりした場合は、それ自体が指摘（`unstructured_verification` / `verifier_seat_failed`）として記録され、合格にはなりません。

指摘は課題台帳に記録されます。課題のキーは、理由とソートした対象から作る指紋（SHA-256）です。同じ指摘が再び出れば同じ課題の試行回数が増え、新しい課題にはなりません。合格したラウンドは開いている課題を全て解決済みにしますが、試行回数の履歴は記録に残ります。部分的な合格で試行回数がリセットされることはありません。

エスカレーションは決定的な梯子です。課題の試行回数が 1 なら作り直し（ディスパッチへ）、2 以上で上限未満なら再計画（計画へ）、上限（既定は `max_issue_attempts=5`）に達したら主人の裁定へ。加えて、開いている課題の数が減らないラウンドが続く場合（既定は `no_progress_limit=3`）、ラウンド数の上限（既定は `max_rounds=8`）、予算の超過が、それぞれ独立に主人の裁定または停止へつながります。

## 割り込み（承認と裁定）

割り込みは2種類あります。

- **承認**: 契約の `approvals_required` が空でなければ、計画の後・作業の前に止まります。保留項目は安定した識別子（`APV-` + 単位と契約ハッシュから作るハッシュ）を持ち、選択肢は `approve` / `deny` の2つです。否認されれば単位は中止として閉鎖され、結果記録（`result.json`）が残ります。
- **主人の裁定**: エスカレーションの梯子が最上段に達したとき、または無前進・ラウンド上限のときに止まります。選択肢は `continue`（続行）/ `design`（設計からやり直す）/ `organize`（編成を変える）/ `abort`（中止）の4つで、裁定の対象になった課題の識別子と理由が提示されます。`abort` は単位を中止として閉じ、それ以外は作業へ戻ります（対象課題の試行回数は 1 から数え直します。これは主人の明示的な判断によるもので、部分的な合格によるリセットとは別です）。

どちらの返信も、厳密な解釈（`parse_decision`）を通ります: 返信は辞書でなければならず、識別子が保留項目と完全に一致し、判断の値が型つきの選択肢の集合に含まれ、備考は文字列でなければなりません。1つでも外れれば返信は消費されず、単位は `invalid_host_decision` を理由に一時停止し、保留項目は保留のまま残ります。

## 予算と停止

予算は契約の `budget` から作られ、経路の判定点で毎回照合されます。超過した次元（トークン、席呼び出し、経過時間、成果物バイト数）があれば、単位は停止の段へ進みます。停止の段は `stop_report.json`（単位、段、ラウンド、停止理由、開いている課題、使った予算、保留中の判断、成果物の参照）を書いて、単位を一時停止状態にします。停止理由はコード化されています: `contract_hash_mismatch`、`budget_exceeded:<次元>`、`planner_seat_failed`、`synthesis_seat_failed`、`invalid_host_decision`、`no_pending_decision` など。

## チェックポイントと再開

単位ごとに SQLite のチェックポイントファイル（`units/<unit-id>/checkpoints.sqlite`）を持ち、スレッド ID は単位 ID です。再開は2通りあります: 割り込みへの判断つきで再開する `resume` と、判断なしで再開する `resume_without_decision`（クラッシュ後の復旧用）。チェックポイントはプロセスをまたいで有効で、あるプロセスで割り込まれた単位を別のプロセスがチェックポイントだけから再開できます。保留中の判断はチェックポイントの状態から読まれ、`pending-decision.json` は主人が読むための写しです。

## 状態遷移図

```mermaid
stateDiagram-v2
    [*] --> intake
    intake --> plan: 契約を凍結
    intake --> stop: ハッシュ不一致
    plan --> approval_gate: 計画と責任記録
    plan --> stop: 計画席の失敗 / 予算超過
    approval_gate --> dispatch: 承認あり、または承認不要
    approval_gate --> close: 否認（中止として閉鎖）
    approval_gate --> stop: 不正な返信
    dispatch --> work_package: 実装・レビュー系
    dispatch --> research_question: 調査系
    work_package --> package_join
    research_question --> synthesize
    package_join --> verify
    synthesize --> verify
    synthesize --> stop: 統合席の失敗
    verify --> close: 合格
    verify --> dispatch: 課題あり・作り直し
    verify --> plan: 課題あり・再計画
    verify --> host_decision: 梯子の最上段 / 無前進 / ラウンド上限
    host_decision --> dispatch: 続行・設計・編成
    host_decision --> close: 中止
    host_decision --> stop: 不正な返信
    close --> [*]
    stop --> [*]
```
