# co-test-driver

組込み製品向けのテストケース生成・実行を、非同期の検証ジョブとして提供する FastAPI アプリケーションです。

## 起動

Windowsでは、MCP、co-test-driver、ビルド済みUIをまとめて起動できます。

```powershell
.\debug\start-all.ps1
```

既定では兄弟ディレクトリの`ai26-pot-test-env`と`ai26-pot-application`を利用し、ブラウザでUIを開きます。
停止は`.\debug\stop-all.ps1`を実行します。ログとPID情報は`debug/.run/`へ保存されます。
依存同期やUIビルドを省略する場合は`-SkipSync`、`-SkipWebBuild`を指定できます。

`start-all.ps1`は既存サーバーを再起動しません。管理下のサーバーを再利用しても所有情報を保持し、
WindowsのPythonランチャーではなく実際の待受PIDと起動日時を記録します。
8000番の既存APIにレポート機能がない場合は、起動成功とせずPIDを示してエラーにします。
別ターミナルで起動したサーバーや、以前の起動記録で管理情報が失われたサーバーは、
`stop-all.ps1`では停止せず、残っているPIDとポートを警告します。そのプロセスを確認して手動停止してください。
古い記録で起動日時が不明な場合やPIDが再利用されている場合も、誤停止を防ぐため自動停止しません。

Agentic 検証を利用する場合は、先に別ターミナルで ai-gen-test MCP を起動します。

```powershell
Set-Location C:\dev\ai-gen-test
uv sync
uv run python -m mcp_server.server
```

co-test-driver は MCP プロセスを起動・停止しません。既定では `http://127.0.0.1:8001/mcp` へ接続します。

```powershell
uv sync
Set-Location web
npm install
npm run build
Set-Location ..
uv run uvicorn src.api.app:app --host 0.0.0.0 --port 8000
```

API 仕様は起動後に `http://localhost:8000/docs` で確認できます。
検証ワークスペースは `http://localhost:8000/ui/` で利用できます。

## 検証の開始

UIでは「要求仕様書」欄にサーバーから参照できるファイルのパスを入力します。
「要求仕様書を追加」で複数件を指定でき、不要な欄は「削除」で取り除けます。要求仕様書は1件以上必要です。

```http
POST /verifications
Content-Type: application/json

{
	"workflow_step_id": "system-test-01",
	"source_documents": [
		{
			"type": "requirement_spec",
			"title": "要求仕様書",
			"artifact": {"path": "C:/dev/ai26/resource/input/pot-spec-v6.pdf"}
		}
	],
	"product": {
		"path": "C:/dev/ai26/ai26-pot-application"
	},
	"test_environment_id": "ai-gen-test",
	"idempotency_key": "workflow-123-system-test-01-v1",
	"callback_url": "https://workflow.example.com/hooks/verification",
	"require_approval": false,
	"review_scenarios": true,
	"require_result_approval": true,
	"max_repair_rounds": 2
}
```

`source_documents`の`type`は`product_spec`、`requirement_spec`、`change_spec`、`other`を指定できます。
複数資料は種別・タイトル・出典を保持したままAIへ渡されます。従来の`requirements`も互換入力として利用できます。
テストケースのAPI情報は、`test_environment_id`で選択した環境のMCP Resourceから取得します。
既定URIは`pot-sim://docs/test-case-rules`です。APIリクエストでI/F資料のパスを指定する必要はありません。
入力資料はジョブの`inputs/`へコピーし、MCP Resourceは`inputs/mcp-interface.md`へ保存します。
元パスまたはResource URI、用途、スナップショットパス、SHA-256は`source-manifest.json`へ記録します。

成果物参照には `path`、または `CO_TEST_DRIVER_ARTIFACT_ROOT` を基準とする `version` を指定します。
`ai-gen-test` 環境の `product` は `CMakeLists.txt` と `src_cpp/` を含む製品ソースルートを指します。
対象の C/C++ ソースは content-addressed blob として MCP へ送信され、ビルド後にテストされます。
ディレクトリに `sha256` は指定できません。

状態値は `accepted`、`generating_scenarios`、`reviewing_scenarios`、`generating_testcases`、
`validating_testcases`、`repairing_generated_testcases`、
`awaiting_approval`、`uploading_product`、
`executing_tests`、`analyzing_results`、`repairing_testcases`、`awaiting_result_approval`、
`completed`、`completed_ok`、`completed_ng`、`error`、`canceled` です。
状態レスポンスには MCP の `remote_status`、`remote_phase`、現在の `agent_round`、`max_rounds`、
`repair_count`も含まれます。
同一の冪等キーと同一入力は既存ジョブを返し、異なる入力には `409 Conflict` を返します。

Agent は初期テストの結果と要求上の未検証観点を分析し、必要なら追加テストを生成します。既定では最大3ラウンドで、
追加観点がなくなれば早期終了します。`require_approval=true` の場合、承認対象は初期テストだけです。
`POST /verifications/{id}/approve` の後に生成される追加テストは自動実行されます。

`review_scenarios=true` の場合、AIが初期シナリオを生成した後に `reviewing_scenarios` で停止します。
`GET /verifications/{id}/scenarios` でシナリオを取得し、レビュー後に
`POST /verifications/{id}/scenarios/approve` を呼ぶとテストケース生成へ進みます。

シナリオの作成・推敲中に、テスト内容に影響する要求の曖昧さや矛盾が見つかると、
レビュー画面の「要求の確認」に該当箇所と質問が表示されます。各項目で回答案を選ぶか、
自由入力で回答してください。全項目に回答するとAIが見直しを行い、必要なら追加の確認項目を表示します。
追加確認が不要になったら、変更提案を採用して回答を反映します。未解決の項目がある間はシナリオを確定できません。
既存クライアントとの互換性のため、既定値は `false` です。

レビュー中は、現在の `revision` を指定してAIへ改訂を依頼できます。

```http
POST /verifications/{id}/scenarios/messages
Content-Type: application/json

{
	"message": "停電復旧時のシナリオを追加してください",
	"base_revision": 1
}
```

確認項目がある場合は、`GET /verifications/{id}/scenarios` の `questions` に含まれる
`question_id` をキーにした `answers` を、`message` の代わりに同じエンドポイントへ送信します。

```json
{
	"base_revision": 1,
	"answers": {"<question_id>": "停電前の設定を復元する"}
}
```

AIが確認を求めた場合、応答は `questions` を含むレビューデータです。シナリオの現在版は変更されません。
確認を求めない場合、応答にはAIの回答、変更理由、変更後の完全なシナリオ、`add`・`update`・`remove`形式の差分、
`proposal_id`が含まれます。提案時点では現在版は変更されません。内容を確認して次のいずれかを呼びます。

```http
POST /verifications/{id}/scenarios/proposals/{proposal_id}/accept
POST /verifications/{id}/scenarios/proposals/{proposal_id}/reject
```

採用すると新しいrevisionが作成されます。古いrevisionを元にした依頼や提案の採用は`409 Conflict`になります。
未処理の提案が残っている間は、シナリオ全体を承認してテストケース生成へ進むことはできません。
各シナリオ、観点、テストケースには`scenario_id`、`viewpoint_ids`、`testcase_id`が付与されます。
推敲や自動修復でも既存要素のIDを維持します。新しいケースは共通メタデータと環境固有の`payload`を分離し、
外部runnerやMCPへは`payload`だけを送信します。環境自身が同名のID項目を持つ場合も干渉しません。

## テストケースの事前検証

生成したテストケースは、製品ソースのアップロードやテスト実行より前に環境契約のJSON Schemaで検証します。
環境が検証ツールを提供する場合はリモート検証も行います。契約未設定の従来`ai-gen-test`環境では
従来どおり`validate_test_case`を使用します。検証NGの場合は項目別エラーと固定済みの契約・I/F資料を使って
AIが最大2回修復します。初回生成、追加生成、スキーマ修正、NG分析後の修正で同じ契約を使用します。

テストケースの初回・追加生成では、I/F資料で観測できる範囲で、同じケース実行の操作前後に
テスト対象が実際に受け取った入力と、実際に出した出力を記録するようAIへ指示します。
環境の設定値や期待値は実測値と区別します。観測できない信号は追加せず、仕様が許す説明欄に制約を記載します。
修復時も影響を受けない観測は維持するよう指示します。テスト環境が該当の実測値を返さない場合は、
テストケースの生成だけでは境界を観測できません。シナリオ生成や実行環境のI/Fは変更しません。

新しい`payload`は真偽値配列・数値・文字列・`null`をそのまま保持し、環境仕様にない型変換や項目の除去をしません。
AIからは厳密な構造化レスポンスの`payload_json`文字列として受け取り、JSON解析後に環境側Schemaを適用します。
初回のテストケース生成中にAIの出力をJSONとして解析できない場合は、該当シナリオのみ最大2回再生成します。
それでも失敗した場合は、状態APIの`error_details`に`TESTCASE_GENERATION_FAILED`とシナリオ番号、解析エラーの理由を返します。
過去のフラット形式のケースだけは、互換動作として追跡フィールドと`null`を除去します。

各試行は`testcase-validation-attempt-{n}.json`へ保存され、成果物APIの`testcase_validations`から参照できます。
2回の修復後も不正な場合は実行せず`error`となり、状態APIの`error_details`にエラーコード、JSONパス、理由、
受信値が格納されます。UIのエラー画面でも同じ内容を確認できます。

```powershell
$id = '<verification-id>'
(Invoke-RestMethod "http://127.0.0.1:8000/verifications/$id").error_details |
	ConvertTo-Json -Depth 10
```

## NG分析と自動修復

Failまたは実行不能の結果は、AIが`testcase_defect`、`product_or_spec_defect`、
`environment_defect`、`unknown`に分類します。分析には事実、推測、対象ケース、信頼度、推奨アクションが含まれます。

`testcase_defect`かつ`max_repair_rounds`未満の場合だけ、I/F仕様に基づいてケースを修正し再実行します。
修正版が元と同一の場合は循環を避けるため停止します。各ケース版、実行ラウンド、分析結果は上書きせず成果物として保持されます。
SQLiteの`testcase_revisions`、`execution_rounds`、`result_analyses`には、版の親子関係とSHA-256、
ラウンドごとの参照版・判定・件数・MCP test ID、構造化分析を保存します。

## テスト結果の承認

`require_result_approval=true`の場合、実行後は`awaiting_result_approval`で停止します。

結果画面の「検証結果の詳細」では、シナリオ → テストケース → ステップの順に展開できます。
NGとタイムアウトは自動展開され、判定項目ごとの期待値・実際値・失敗理由を確認できます。
「NGのみ」で失敗ケースに絞り込み、実行ラウンドを切り替えて修復前後の結果を比較できます。
完了後も結果ツリーは表示され、`/ui/?verification=<verification-id>`で既存の検証を再表示できます。
シナリオとの対応がない追加ケースは別グループに表示し、未実行・スキップ・結果不明はOKと区別します。

成果物APIの`execution_logs`には全実行ラウンドのログが含まれます。以後のMCP実行ログはラウンドごとの
テストケース入力も保存するため、後続の自動修復で手順が変わっても過去の実行手順を確認できます。
従来のログは記録済みのステップ・判定結果を表示し、存在しない実際値を補完しません。

```http
POST /verifications/{id}/result-approval
Content-Type: application/json

{
	"action": "complete_ok",
	"reason": null
}
```

結果承認時の`action`には`restart_from_scenarios`、`restart_from_execution`、`complete_ng`、`complete_ok`を指定できます。
実行判定と異なる完了判定には理由が必要です。やり直しは同じ検証IDで過去の成果物を保持したまま新しいcycleを開始します。
「テスト実行からやり直す」 (`restart_from_execution`) は直前のテストケースを再利用し、シナリオやケースを再生成しません。
ケース生成中に失敗して確定シナリオだけが残っている場合は、エラー画面の「テストケース生成を再試行」
(`retry_testcase_generation`) でシナリオを確定し直さずケース生成へ戻れます。

## フィードバックレポート

結果承認待ち・完了・エラー終了の検証では、画面下部の「フィードバックレポート」から
要求と実行記録に基づくAI分析を生成し、MarkdownとJSONでダウンロードできます。
製品への指摘、テスト環境・ケースへの指摘、要求の曖昧さ・判断保留事項を分け、
各指摘に優先度、観測事実と引用、原因仮説、修正・調査の提案、再検証条件を記載します。
各指摘の「アプリケーション境界の入出力と切り分け」では、実測した入力・出力の値の変化を要求と照合し、
「不具合を観測」「不具合の可能性が高い」「観測範囲では要求どおり」「判定保留」のいずれかを記載します。
テスト環境・ケース・観測方法で説明できる要因も別記します。テスト手順の設定値・期待値は境界の実測値とは区別し、
同じケース実行の入力・出力と要求が確認できなければ、アプリケーション側の判定は保留します。
製品や環境の自動修正は行いません。AIの提案は担当者が確認してください。

```http
POST /verifications/{id}/feedback-reports
GET /verifications/{id}/feedback-reports
GET /verifications/{id}/feedback-reports/{report_id}
GET /verifications/{id}/feedback-reports/{report_id}/download?format=markdown
GET /verifications/{id}/feedback-reports/{report_id}/download?format=json
```

生成要求は`202`で生成状態を返し、`generating` → `completed`または`failed`へ遷移します。
証拠のコピー・文字抽出は受付時、AI分析は別のワーカーで実行します。
生成中の重複要求と、未完成・失敗したレポートのダウンロードは`409`です。
検証やレポートが存在しない場合、または生成済みファイルが欠落した場合は`404`です。
履歴の`stale=true`は、証拠固定後に承認・再開などで検証が更新されたことを表します。
承認前のレポートも出力でき、実行判定と承認判定は別々に記載します。
承認済みのレポートでは、承認記録の整数ID・判断理由・判定・日時も保存済みデータのままJSONに保持します。

出力は通常`data/verifications/{id}/feedback-reports/{report_id}/`に保存します。
`feedback-report.md`と`feedback-report.json`は同じ構造化分析から作成され、
JSONには固定した証拠の内容・SHA-256・参照位置・AIモデル・スキーマ版も含まれます。
入力スナップショットとコピーしたファイルも同じフォルダーへ保存します。
再生成時は新しいIDを付け、旧版を保持します。既存の結果サマリー`report.json`とは独立しています。

要求は検証時のスナップショットを使い、元ファイルの現在の内容で補完しません。
JSON Pointerと引用文字列を検証し、存在しない証拠を参照するAI出力は生成失敗として通知します。
JSONの引用では空白・インデント・キー順だけの違いを許容しますが、値の変更やキーの追加・削除は拒否します。
文字列の引用は空白・改行も含めて原文との一致を検証します。
件数は実行記録を使用し、未記録の件数・実際値・要求網羅率を推定しません。
欠落・破損・ハッシュ不一致の資料は分析根拠から除外し、制約として明示します。
PDFは`pdfminer.six`でページごとに文字抽出し、Unicode対応表のないAdobe-Japan1などのCIDフォントにも対応します。
空白ページを含めてページ番号を維持し、ページ内の入れ子のテキストも収集します。
再生成時には保存済みの元PDFから再抽出し、過去のレポートのスナップショットは書き換えません。
画像PDFのOCR、ソース解析による修正関数の特定、
実行時に記録されていないコミットID・ビルド版の復元には対応していません。

AI接続には既存の`exmgai`設定と`gpt-6-luna`を使用し、固定した要求・ログなどを送信します。
元ファイルのローカルパスが出力に含まれるため、外部共有前に内容を確認してください。
AI障害・出力不正・保存失敗はレポートの`error`に記録され、検証自体の状態や結果は変えません。
AI分析は、NG・タイムアウト・実行不能・結果不明や、検証処理中のエラーに絞ります。
OKのみのケース明細はAIに送らず、対象ケースの入力・再実行結果と、対応するシナリオだけを送ります。
要求・環境仕様や検証全体の件数・承認記録は根拠や背景として参照し、元の証拠はすべて保存します。
記録上すべてOKで対象のエラーがない場合は、AIを呼び出さずに指摘なしのレポートを生成します。
AIに送る場合はJSONを抜粋・分割し、各リクエストの入力をデプロイ設定から求めた上限以内に収めます。
計数には既存AIライブラリと同じ`o200k_base`を使用し、応答Schemaとメッセージの余白も含めます。
これは入力の見積もり上限であり、Azure側のTPM割当や出力分を保証するものではありません。
正常な事前検証・生成途中・追加判断に含まれるケース本文はAIに送信しません。
事前検証NGの受信値・エラーは分析し、エラー位置から該当ケースを特定できる場合はそのケース本文も送信します。
AI入力の値には、原文からアプリが作成した引用候補IDを`{citation_id, value}`として付けます。
参照位置はアプリ側で管理し、本文を別の候補一覧へ重複送信しません。
配列内の短い構造化レコードはまとめて候補にし、元のJSON構造を維持した引用へ復元します。
項目を省略したレコードは全体を引用せず、元データと一致する各フィールドを候補にします。
省略の結果空になったオブジェクトには候補IDを付けず、実際に空だった元データと区別します。
AIはこの分割の候補IDだけを選び、証拠ID・JSON Pointer・引用文字列を自由生成しません。
アプリが候補IDを元証拠の参照位置と原文へ復元し、従来の厳密な引用検証を行います。
AI接続前にも、選択された候補だけでなく全候補を元の証拠と照合します。
不正な候補があればAIを呼ばずに失敗として通知します。
未提示・不明の候補IDや、要求資料でない候補の要求欄への指定は拒否します。
長い文字列の候補は最大500文字に区切ります。空文字列・空白だけの値には候補IDを付けません。
候補IDの付与分だけ入力が増えるため、同じ検証でも従来より分割数・AI呼び出し回数が増える場合があります。
出力JSONは従来どおり`evidence_id`・`pointer`・`quote`を持ち、内部の候補IDは含めません。
境界の入出力を切り分ける方式の`prompt_version`は`5`です。JSONでは各指摘の`application_behavior`に判定・観測・
テスト側の根拠を保存します。過去のレポート・スナップショットはそのまま保持します。
各分割の分析を検証してから統合し、完全に同一の指摘だけを重複除去します。
分割間の因果関係は確認待ちとして明示し、どれかの分割が失敗した場合は完成扱いにしません。
抜粋には要求資料として参照できるかを`requirement_eligible`で明示し、応答スキーマにも制約を指定します。
シナリオ・ケース・実行ログなどを要求の根拠として扱うことはできません。
引用検証に失敗した場合は、該当の分割だけにエラーを伝えて1回再分析し、それでも不正なら失敗として通知します。
不正な引用を自動削除・要求への昇格はしません。再分析用に入力枠1,024トークンを確保し、再送時も上限を検証します。

HTTP 429の場合は`Retry-After`（秒数またはHTTP日時）・`retry-after-ms`を尊重し、
各AI呼び出しの待機合計が900秒（15分）以内の範囲で同じ分割を再試行します。
分析済みの分割はやり直しません。待機時間が指定されない場合は60秒、120秒、以降240秒で再試行します。
次の待機で上限を超える場合は、指定時間を短縮して再試行せず、生成失敗として通知します。
レポートのAI呼び出しはAPIプロセス内で直列化し、検証処理自体のAI呼び出しは変更しません。
UIには「分割n/Nを分析中」「利用上限のため待機中」を表示します。
制限が継続する場合は、時間を空けるか、入力上限・AzureのTPM/RPM割当を見直してください。
サーバー再起動で中断した生成は失敗として履歴に残り、UIから再生成できます。
既存の検証ジョブと同様、ジョブを所有するAPIプロセスは単一で運用してください。

## テスト環境

### 契約駆動のMCP環境

MCP標準はテスト投入・状態取得などの業務ツール名を定めていないため、環境が以下の契約をResourceとして公開し、
co-testerがそのURIを設定で指定する方式です。既存のシナリオレビュー、結果承認、修正履歴は共通で利用できます。

```toml
[[environments]]
id = 'network-check'
name = 'Network checks'
backend = 'mcp-contract'
url = 'http://127.0.0.1:8002/mcp'
interface_resource_uri = 'network://docs/checks'
contract_resource_uri = 'network://contracts/checks-v1'
max_rounds = 3
timeout_seconds = 300.0
```

`interface_resource_uri`は生成時に使う説明資料、`contract_resource_uri`は次のJSONを返すResourceです。
この例はポットの`setup`や`steps`を持たない、ネットワーク検査専用のケースです。

```json
{
	"profile_version": "1",
	"environment_version": "network-v1",
	"case_schema": {
		"$schema": "https://json-schema.org/draft/2020-12/schema",
		"type": "object",
		"required": ["request", "expected"],
		"additionalProperties": false,
		"properties": {
			"request": {"type": "string"},
			"expected": {"type": "array", "items": {"type": "boolean"}}
		}
	},
	"batch_field": "checks",
	"execution": {
		"mode": "sync",
		"submit_tool": "probe_network",
		"payload_argument": "specs",
		"source_upload": "none",
		"cases_pointer": "/checks",
		"case_key_pointer": "/endpoint",
		"payload_key_pointer": "/request",
		"case_status_pointer": "/outcome",
		"canonical_steps_pointer": null,
		"status_map": {"ok": "passed", "bad": "failed"}
	}
}
```

この契約では`probe_network({"specs":{"checks":[{"request":"/health","expected":[true,false]}]}})`を呼び、
`{"checks":[{"endpoint":"/health","outcome":"ok"}]}`を結果として受け取ります。
`batch_field`が文字列ならそのキーでケース配列を包み、`null`なら配列を直接渡します。
必要に応じて`batch_schema`でバッチ全体も検証できます。1ケースはJSONオブジェクトに限定しています。
JSON Schemaは`$defs`と`#...`のローカル参照に対応し、外部参照は固定性を保つため拒否します。

- `validate_tool`と任意の`validation_argument`を指定すると、実行前に`{"valid":true,"errors":[]}`形式の検証を行います。
- `arguments`は投入時の追加固定引数です。`payload_argument`と衝突する設定は拒否します。
	契約はAIにも渡されるため、認証情報や秘密のトークンは含めないでください。
- `mode="job"`の場合は`status_tool`、`result_tool`、`cancel_tool`が必須です。
	`id_pointer`、`id_argument`、`status_pointer`、`terminal_statuses`、`canceled_statuses`で非同期プロトコルを指定します。
	既定は`/test_id`、`test_id`、`/status`、`completed/failed/cancelled/expired`、`cancelled`です。
- `source_upload="none"`ではC++ソースもソースアップロードAPIも不要です。
	`product`は共通の成果物参照として残りますが、このプロファイルでは送信しません。
	ポット互換のソース配布を使う場合だけ`source_upload="pot-source"`を指定します。
- 実行時はMCPの`tools/list`と各ツールの入力Schemaを確認し、契約と不一致なら投入を停止します。
	サーバー固有の複雑な配布・引数変換プロトコルには専用アダプターが必要です。

`cases_pointer`以下のケース結果を共通形式へ正規化し、元の応答は`raw_response`に保持します。
共通IDによる対応付けを優先し、IDがない場合は`case_key_pointer`と`payload_key_pointer`の一意な値を照合します。
順序が保証された環境だけ`ordered_results=true`を指定できます。欠落・不明な対応・未定義のステータスは
実行不能として集計し、空の結果をPassにしません。
ステップのない環境はケース単位で結果ツリーに表示します。共通形式のステップ結果を提供する場合だけ
`canonical_steps_pointer`（例:`/steps`）を指定します。共通ステップは`index`、`description`、`status`、
`assertions`（`field`、`op`、`expected`、`actual`、`passed`等）を使用します。

契約は`inputs/environment-contract.json`へ固定し、Resource URI・環境版・SHA-256を`source-manifest.json`に記録します。
後続の追加生成・修正・再実行はライブの契約を読み直さず、固定契約の改変・欠落はエラーにします。
新しい環境版への移行は新しい検証ジョブまたは新しいcycleで行ってください。

### 既存環境の互換性

現在の`ai-gen-test`と`command`設定は変更せず使えます。機械可読契約がない場合は
`inputs/legacy-environment.json`とマニフェストに互換モードを記録し、ローカルSchema検証済みとは扱いません。
`ai-gen-test`は従来のMCP検証、`command`は従来のrunnerに委ねます。
`contract_resource_uri`を追加すると、どちらも環境Schemaによるローカル検証に移行できます。
既存ポット用Pydanticモデルは過去の形式用に残していますが、以後のAI生成・追加・修正には使用しません。

ポットを`mcp-contract`へ移す場合は、MCP側で実際のケースSchemaを契約Resourceとして公開し、
`batch_field="scenarios"`、`source_upload="pot-source"`、`mode="job"`、既存の投入・状態・結果・キャンセル用の
ツール名と引数を契約に指定します。説明資料だけからSchemaを推測・固定しないでください。

`backend = 'ai-gen-test'` の環境では、次の設定を利用できます。

| キー | 既定値 | 説明 |
|---|---|---|
| `url` | 必須 | Streamable HTTP MCP URL |
| `resource_url` | `url` | API情報Resourceを提供するStreamable HTTP MCP URL |
| `interface_resource_uri` | `pot-sim://docs/test-case-rules` | テストケース生成・修復に使うAPI情報Resource URI |
| `base_revision` | `baseline` | source manifest の基準リビジョン |
| `max_rounds` | `3` | 初期実行を含む最大ラウンド数 |
| `poll_interval_seconds` | `0.5` | リモート状態の確認間隔 |
| `timeout_seconds` | `300` | MCP 接続・ジョブ待機の上限秒数 |

既存の command runner を利用する場合は、[test-environments.toml](test-environments.toml) の `command` が
テストケースごとに実行されます。Command環境ではAPI情報取得用の`resource_url`を指定してください。
以下のプレースホルダーを利用できます。

- `{product_path}`: 製品ソフトウェアのパス
- `{testcase_path}`: 1 件分のテストケース JSON
- `{result_path}`: runner が結果を書き込むパス
- `{work_dir}`: ジョブの作業ディレクトリ

runner は `{result_path}` に次の形式の JSON を書き込み、終了コード `0` で終了してください。

```json
{
	"name": "testcase-name",
	"status": "pass",
	"detail": "optional execution detail"
}
```

`status` は `pass`、`fail`、`unable` のいずれかです。終了コードが非 `0`、または結果ファイルがない場合は `unable` として集計されます。

## 設定

| 環境変数 | 既定値 | 説明 |
|---|---|---|
| `CO_TEST_DRIVER_DATA_DIR` | `data` | SQLite DB とジョブ成果物の保存先 |
| `CO_TEST_DRIVER_ARTIFACT_ROOT` | プロジェクトルート | `version` 参照の基準ディレクトリ |
| `CO_TEST_DRIVER_ENVIRONMENTS` | `test-environments.toml` | テスト環境設定ファイル |
| `CO_TEST_REPORT_MAX_INPUT_TOKENS` | 未指定 | レポート分析の1リクエストあたり入力トークン見積もり上限を、デプロイ設定から算出した値より下げる場合に指定 |

レポート分析の入力上限は、`env.toml` の対象モデルに設定したデプロイ環境の
`context_window - max_output_tokens` です。環境変数を指定した場合は小さい方の値を使います。
`max_output_tokens` は入力計画で確保する出力用の余白であり、レポートのAPIリクエストには出力上限として送信しません。
初回の入力分割では、入力上限の中に引用の再分析用の余白も確保します。

完了またはエラー時の Webhook は最大 3 回送信されます。結果や成果物はそれぞれ
`GET /verifications/{id}/result`、`GET /verifications/{id}/artifacts` から再取得できます。
成果物レスポンスの`source_manifest`、`testcase_revisions`、`execution_rounds`、`result_analysis_records`から
入力と実行の監査履歴を取得でき、
結果承認画面にもケース版と実行ラウンドが表示されます。
Agentic 検証では `execution-log.json` に全ラウンドの MCP 結果、`agent-decisions.json` に追加テスト判断と
停止理由が保存されます。

## テスト

```powershell
uv run python -m unittest discover -s tests -v
uv run flake8 src/api src/creators src/schemas tests --max-line-length=120

Set-Location web
npm run build
npm run test:e2e
```

UIテストの接続先を変える場合は、`CO_TEST_UI_URL`にUIのURL（末尾`/ui/`）を指定します。