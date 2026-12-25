# 運用

## 死活の判定

段のイベントのたびに、単位は `heartbeat.json`（段、時刻、ラウンド）を書きます。ウォッチドッグ（`watchdog.scan_units`）は各単位の `status.json` と `heartbeat.json` を読み、ハートビートが無い、または古さが閾値（既定900秒）を超えた単位を停滞として報告します。完了（done）・中止（aborted）・一時停止（paused）の単位は停滞として数えません。プロセスの生存を配備側が知っている場合は、それを判定に加えることもできます（`alive` コールバック）。

判定はファイルの実物に基づきます。「稼働中」という表示やフラグだけを根拠に、生きているとは判定しません。

## 予算と停止レポート

単位が停止の段へ進むと、`stop_report.json` が書かれます: 単位 ID、段、ラウンド、停止理由、状態、開いている課題、使った予算、保留中の判断、成果物の参照。停止理由の主なもの:

- `contract_hash_mismatch`: 凍結した契約のハッシュが一致しない
- `budget_exceeded:<次元>`: 予算の次元（tokens / seat_calls / wall_seconds / artifact_bytes）の超過
- `planner_seat_failed` / `synthesis_seat_failed`: 計画席・統合席の失敗
- `invalid_host_decision`: 返信が厳密な解釈を通らなかった（保留項目は保留のまま）
- `no_pending_decision`: 判断なしに再開しようとしたが、保留中の判断が無い

## 状態の見方

- CLI: `python -m orchestrator_v5 status --root <state-root> --unit-id <id>` が1画面の状態を返します（単位 ID、段、状態、ラウンド、仕事の種別、サイズ、開いている課題の数、停止理由、次に選べる選択肢）
- `units/<id>/status.json`: 状態の写し。`units/<id>/pending-decision.json`: 保留中の判断の写し
- `events.jsonl`: 全単位のイベントログ（append-only）
- 閉鎖時: `units/<id>/artifacts/result.json` に結果記録（単位 ID、状態、仕事の種別、サイズ、ラウンド、検証結果、課題の要約）が残ります

## 進捗の見える化の範囲

この版のカーネルが提供する進捗の見える化は、状態ファイルと CLI の状態表示の範囲です。プッシュ通知の経路はカーネルに含まれません。配備側が通知を要する場合は、`status.json` や `stop_report.json` の出現・変化を監視する形で接続します（ファイルが正本であり、通知はその写しです）。

## 冪等性

副作用を伴う操作の冪等キーは `idempotency_key(unit_id, action, subject)` で決定的に作られます。同じ単位・同じ操作・同じ対象の再実行は同じキーになり、二重の実行を防ぐ側で使えます。
