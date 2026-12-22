# AIComment - Lessons Learned

## Patterns & Rules
_Updated after corrections to prevent repeated mistakes._

### P-001: Silent skip is worse than loud failure
At 1000+ scale, `pdf_reader.extract_text()` returning `""` for unreadable PDFs causes the upstream pipeline to silently increment `stats["skip"]` without surfacing which PDFs failed. **Rule**: every component that can fail to produce output must classify the failure mode (not just return empty) and emit it to a manifest, not just a log line. See `scripts/triage_pdfs.py` for the canonical pattern.

### P-002: Re-runs must be idempotent before they can be safe
Gmail drafts are visible to humans; sending duplicates erodes trust. The Sheets `状態` column is the only durability bridge across runs. **Rule**: any code path that creates external side effects (Gmail drafts, Sheets writes) must be preceded by an audit step that reads the current state. See `scripts/audit_idempotency.py`.

### P-003: "完了" without observable output is a bug, not a state
If Sheets says `完了` but no Gmail draft exists for that person, the pipeline succeeded in the wrong layer. **Rule**: status updates and side-effect emissions must be transactionally co-located, or compensated by a reconciliation pass. The reconciliation pass is `idempotency-guardian`.

### P-004: Sample, don't trust
`pypdf` and `reportlab` both return success codes for outputs that humans would reject (blank page, missing comment, wrong font). **Rule**: any pipeline that produces customer-facing artifacts must end with a sampling validator that round-trips the output through the same readers customers use. See `scripts/verify_output.py`.

### P-005: Budget is a first-class limit
Without a budget gate, a misconfigured prompt + 1000 PDFs can produce $250+ of unintended spend. **Rule**: cost estimation must precede every large batch submission, and the kill switch must halt (not throttle silently) at the configured budget.

### P-006: Specialized agents own one failure mode each
The five-agent team in `.claude/agents/` each owns exactly one failure class from this lessons file. Adding a sixth agent should follow the same discipline: identify a distinct failure mode in production, not a hypothetical concern.

### P-007: API capability flags ≠ resource ownership
PR #8 added `supportsAllDrives=True` to every Drive API call assuming that would resolve `storageQuotaExceeded`. It did not. The flag only allows the API to *interact with* shared drives; it does not change the *ownership* of newly-created files. Service accounts always own files they upload, and have 0 GB quota — so uploads to My Drive folders fail even with the flag set. **Rule**: when an API error mentions "quota" or "ownership", trace which principal actually owns the resource, not which permissions the principal has been granted. The fix here was to switch Drive writes to OAuth user delegation so files are owned by the user (who has quota), not the service account.

### P-008: クラウド完結が前提（ローカルPCは存在しないものとして設計せよ）
ユーザーはローカルPCでの実行を一切しない。OAuthのようにブラウザ認証が必要な処理でも、Codespaces / Cloud Shell / GitHub Actions の範囲で完結する手段（手動URL貼付フロー、デバイスフロー、Webクライアント型OAuth + Codespaces転送URL登録など）を最初から検討すること。**Rule**: 「ローカルでこうしてください」という回答は、このプロジェクトでは誤りである。提案前に「これはクラウド環境で動くか？」を必ず確認する。クラウド環境で動かない場合は、動くようにスクリプト/設定を修正することが正しい解決策であり、ローカル実行への退避は禁止。

### P-009: 同一性の判定は表示と分離せよ（外部ストレージでの重複防止）
`drive_client.find_or_create_folder` は完全一致でフォルダを検索していたため、AIが抽出した医院名に軽微な表記揺れ（「医療法人 かがやき歯科」と「医療法人かがやき歯科」など）があると別フォルダが作成され、Drive 上で重複が発生した。LLM 生成の自由テキストをキー（フォルダ名／一意性判定子）として使うとき、**表示用の文字列と同一性判定用の文字列は別物として扱うべき**。**Rule**: 外部ストレージ（Drive・Sheets・DB等）でユーザー由来文字列を一意キーに使う場合、必ず正規化関数（NFKC＋空白除去など）を経由した形で比較すること。新規作成時は元の表記を保持して保存する（表示優先）。比較は正規化形・保存は元表記、という分離が壊れると重複が無声で増殖する。

### P-010: ページング API は常に nextPageToken をループせよ（「最初の N 件」で打ち切らない）
`drive_client.find_or_create_folder` は `pageSize=1000` で `files().list()` を 1 回だけ呼んでおり、親フォルダに 1001 件以上のフォルダがある場合、2 ページ目以降にある既存フォルダを見落として重複作成していた（QA Phase 2 で発覚、HIGH severity）。Drive・Gmail・Sheets を含む Google API は仕様上 1 ページ最大 ~1000 件しか返さず、「pageSize を上げて 1 回で取り切る」という最適化は将来的に必ず破綻する。**Rule**: 「ある／無い」を判定する全ての list 系 API 呼び出しは、`nextPageToken` を辿るループとして実装する（途中で一致が見つかった時点で早期 break するのは可）。「N 件以下と決め打って 1 回で取得」する設計は禁止。`list_pdfs` のループパターンを正規実装として参照すること。

### P-011: ファイル名生成は OS 由来の上限を生成側で必ず保証せよ（sanitize ≠ 長さ制御）
`pdf_merger.make_output_filename` は `_sanitize_filename` で危険文字を除去するだけで、3 セクションを `f"{a}＿{b}＿{c}.pdf"` で結合した結果が 255 バイトを超えても通してしまっていた。ext4 / NTFS / FAT すべて 255 バイトが上限であり、本番で「File name too long」エラーになる（QA Phase 2 で発覚、MEDIUM severity）。`sanitize` 関数の責務は「危険な文字を除く」のみで、「長さを満たす」ではないことを常に意識すべき。**Rule**: ファイル名・URL パスセグメント・DB 列など、外部システムに渡る文字列を生成する関数は、各セクションを sanitize した後に、最終結合形が外部システムの上限（バイト長 or 文字長）以内になることを **assertion で不変条件として固定** する。文字数（`len(str)`）ではなく **UTF-8 バイト長**（`len(str.encode('utf-8'))`) で測ること（日本語は 1 文字 3 バイト）。各セクションの予算配分は均等割（`budget // N`）から始めて、余ったバイトを末尾セクション（title など最も可変なもの）に回す。

### P-012: 拡張子は単一 source of truth から付与せよ（入力に既に含まれていないか正規化する）
`make_output_filename` は `f"{...}.pdf"` で常に `.pdf` を付与していたが、AI 抽出した `sample_title` に既に `.pdf` が含まれているケース（元ファイル名をそのまま title に転記、Claude 出力が誤って拡張子を含む等）で `x.pdf.pdf` の二重拡張子になっていた（QA Phase 2 で発覚、LOW severity）。「拡張子を付ける／付けない」が複数箇所で判断されると必ず食い違う。**Rule**: ファイル名構築関数は「拡張子を付与する唯一の場所」となるべきで、入力に既に拡張子が含まれている可能性を最終結合前にチェック・除去する（`if name.lower().endswith(".pdf"): name = name[:-4]`）。大小区別なしの比較（`.PDF` `.Pdf` `.pDF` も同一視）を忘れない。同原則は `.tar.gz` のような多段拡張子・`http://` のような URL スキーマ・`@` のような sentinel prefix にも適用する。

### P-013: Convention over Configuration を優先せよ（設定追加の頻度が「新規データ種別ごと」になる設計は破綻する）
プロファイル YAML + GitHub Secrets を新セミナー追加のたびに増やす設計は、種別が増える前提の運用ではコスト青天井になる（新セミナー 1 つにつき YAML 1 ファイル + Secret 2 個 + workflow YAML 編集 + Apps Script の `ALLOWED_PROFILES` 編集 = 5 箇所の同期）。「設定で表現する」より「観測可能な状態（Drive のフォルダ命名）」から派生させる方が、ユーザー側の認知負荷も実装側のメンテナンス負荷も低い。**Rule**: 設定ファイル / Secret 追加の頻度が「新規データ種別ごと」になる設計が見えた時点で、auto-discovery（INPUT_ROOT 配下のサブフォルダを列挙して自動派生する等）への切替を検討する。後方互換のため既存の明示的設定モードは温存し、新方式は **追加機能** として並列に動かす（既存ユーザーの環境を一切壊さない）。表記揺れ吸収（P-009）と pageToken ループ（P-010）は auto-discovery の query にも同じく必須で、フォルダ重複作成 / 1000 件超漏れの両方を防ぐこと。導入実例: `src/discover.py` + `--target-folder` 引数（PR claude/folder-auto-discovery）。

### P-014: 識別子は「生成」より「抽出」を優先せよ（既存の外部識別子がある場合）
管理番号を自動採番していたが、実際には実践事例 PDF のファイル名先頭に既存の管理番号（NNN-NN-N 形式）が埋め込まれていた。システムが独自に番号を生成すると、現場の既存台帳と二重管理になり突合不能になる。**Rule**: 一意識別子が必要なとき、まず「入力データ内に既存の識別子がないか」を確認する。あるならそれを single source of truth として抽出する。生成は最後の手段。抽出時は正規表現でフォーマットを保証し、合致しないデータは警告とともに可視化する（サイレントに代替値を埋めない）。

### P-015: 重複検知は無条件で有効にし、bypass オプションを足さない（再処理は状態の手動修正で行う）
入力フォルダに PDF を継続追加して再実行する運用では、出力一覧シートに既存の管理番号（NNN-NN-N）を持つ PDF を毎回スキップする増分処理が必要になる。このとき「強制再実行（force_reprocess）」のような重複チェックを丸ごと無効化するフラグを足したくなるが、それはコストのかかる download / Claude API 呼び出しを全件で再実行させる足元の地雷であり、CLI フラグ・workflow input・フォーム質問・Apps Script payload と複数レイヤーに分岐を波及させる。重複検知の真の source of truth は「出力一覧シートに行があるか」であって、コードのフラグではない。**Rule**: 重複検知は無条件で有効にする（bypass パスを設けない）。再処理が必要な場合は、出力シートの該当行を手動削除すれば、その管理番号は「未処理」扱いに戻り次回実行で再処理される。状態（シートの行）を直せば挙動が変わる設計にしておけば、コード側に分岐を増やさずに済む。判定は download / API 呼び出しの前に行い、無駄なコストを発生させないこと。

### P-016: 「処理せず通すだけ」の経路はパイプラインの第一級分岐として明示せよ
入力の一部（添付資料 PDF）は AI 処理を一切せず出力へコピーするだけ。これを
メインループ内の if 分岐で「特別扱い」すると、抽出・コメント生成・結合の
各ステップに「これは添付資料だから飛ばす」という条件が散らばり、見落としと
責務の混線を生む。**Rule**: 「通すだけ」のデータは、入力を早期（ファイル名等の
安価な判定）に分類して別経路に振り分ける。メイン経路と passthrough 経路を
それぞれ単純に保ち、両者が合流するのは出力（Drive / シート）だけにする。
passthrough 対象も「処理した」記録は残す（出力一覧シートに種別付きで記録）。

### P-017: 外部 API 呼び出しは一過性エラーへのリトライを最初から組み込む
本番実行中、Google Sheets API が 503（The service is currently unavailable）を
1 回返しただけでワークフロー全体がクラッシュした。Google / 外部 API は 5xx・
429 を一定確率で必ず返す前提で設計すべきで、「1 回叩いて 1 回成功する」ことを
仮定したコードは長時間バッチで必ず破綻する。**Rule**: 外部 API のクライアントは、
一過性エラー（5xx / 429 / タイムアウト）に対する指数バックオフ・リトライを
最初から組み込む。`googleapiclient` なら `execute(num_retries=N)` /
`next_chunk(num_retries=N)`、Anthropic SDK なら組み込みリトライを使う。
リトライ対象は一過性エラーのみ（401/403/404 のような恒久エラーは即座に
失敗させ、無駄な再試行をしない）。
**追記（Phase 29）**: Sheets は `num_retries` をやめ、`sheets_client._execute`（時間予算つき再試行の唯一の持ち主）に移した。理由と規則は P-039。

### P-018: 表示用フォルダ名に識別子を前置するときは「比較は正規化形・保存は元表記」を貫く
医院フォルダ名の先頭に医院番号（管理番号の先頭セグメント）を付与した
（`001_三浦歯科医院`）。識別子（医院番号）は管理番号から機械抽出した
安定値、医院名は AI 抽出値。両者を結合したフォルダ名をキーにすると、AI 抽出
側の表記揺れ（P-009）がそのまま重複フォルダを生む。**Rule**: 表示用の複合
フォルダ名（識別子 + 名前）を作るときも、フォルダの検索・再利用は
`find_or_create_folder` の正規化マッチング（P-009）に委ねる。識別子部分は
機械抽出で安定しているが、名前部分は揺れる前提で設計する。

### P-019: 識別子付き複合フォルダ名は識別子部分でのみマッチさせよ
医院フォルダ名を `<医院番号>_<医院名>` 形式にしたとき、フォルダの照合に
名前全体を使うと、AI 抽出側の医院名表記揺れ（`三浦歯科医院` vs `三浦歯科`
vs `医療法人三浦歯科`）で「同じ医院番号の別フォルダ」が量産される。
NFKC + 空白除去の正規化（P-009）は語そのものの違いを吸収できない。
**Rule**: 識別子と表示名を結合したフォルダ名（例 `<ID>_<表示名>`）の
存在チェックは、**識別子部分でのみ前方一致** で行う。表示名部分は重複
作成の判定材料にしない。新規作成時のフォルダ名には表示名を含めて
良いが、再利用判定では表示名を無視する。識別子が空の場合のみ、
表示名ベースのマッチング（P-009）にフォールバックする。同じ識別子で
複数のフォルダが既存する（このルール導入前にできた重複）場合は、
ID 昇順で決定論的に 1 つ選ぶ + 警告ログに重複一覧を出して手動統合を促す
（自動統合・自動リネームは破壊的変更となるため行わない）。実装例:
`src/drive_client.find_or_create_clinic_folder`。

### P-020: 副作用は本処理の冪等キーに従わせる（独自の重複チェックを足さない）
Gmail 下書き作成を本処理フロー（main / batch_main の Step4）に組み込む際、
「下書きが既にあるか」を独自にチェックしてリトライ・スキップする機構を
作るのは過剰設計になる。下書きは PDF 処理の **副作用** であり、PDF 処理
自体が管理番号で冪等（P-015）になっている以上、副作用も自動的に冪等になる
（PDF 処理がスキップされれば副作用もスキップされる）。逆に、副作用側で
独自の重複検知（draft の subject 検索など）を入れると、(a) 管理番号デデュープ
との二重防壁になりロジックが分散する、(b) 管理番号デデュープが効かない
ケース（管理番号なし PDF）でも副作用だけ動いて整合性が崩れる、(c) ユーザー
が再処理したいとき、出力シート行の削除に加えて draft の削除も必要になり
運用が複雑化する。**Rule**: 副作用（メール下書き / Slack 通知 / Webhook
コール等）は本処理の冪等キーに従わせる。本処理がスキップされたら副作用も
動かない、本処理が再実行されたら副作用も再実行される、という関係を保つ。
副作用側に独自のリトライ・重複チェックを足したくなったら、まず本処理の
冪等キーで十分かを確認する。後からメールアドレスを記入しても、その管理
番号が既に処理済みなら下書きは再作成されない（運用上は問題なし＝再処理
が必要なら出力シートの該当行を手動削除する、と説明しておく）。副作用の
失敗は警告ログだけ出して処理を続行する（fail-soft）。実装例:
`src/main._create_gmail_draft` / `src/batch_main._create_gmail_draft_safe`。

### P-021: 副作用 (Gmail 下書き) と表示用標準化 (医院名) を同じマスターシートに統合する
PR #35 で「メールアドレス一覧シート」（Gmail 下書きの TO/CC 用）を導入した直後、
ユーザーから「既に運用している管理シート（管理番号 / 医院名 / 参加者名 / 会場 /
メールアドレス）を 1 つ使い、医院フォルダの命名にも使いたい」という要望が来た。
別々のシートで lookup する（複数シートを保守する）より、**ユーザーが既に運用
している 1 シートを唯一の真実とする** ほうが運用が単純になる。
**Rule**: 似た用途の lookup（表示用標準化 / 副作用の送信先 など）を別シートに
分けたくなったら、まず「ユーザーが運用している 1 シート」に統合できないかを
検討する。1 シート 2 用途は (a) ユーザーの保守負担が 1 か所に集約される、(b)
データの整合性（同じ医院番号で別シートの医院名が違う等）の心配がない、(c)
新セミナーごとの初期設定が「1 シート + 1 タブ名」だけになる、というメリットが
ある。lookup ミス時の fallback は **用途別に振る舞いを分ける**:
表示用（医院名）→ AI 抽出値で代用 + 警告ログ（処理は続ける）、
副作用（メール送信）→ 宛先空で下書き作成 + 警告ログ（fail-soft、PDF 処理は続ける）。
代用時は必ずログを出す（サイレント代用は事故の元）。実装例: `src/sheets_client.MasterRecord` /
`lookup_clinic_name` / `lookup_email_by_clinic_and_person`。

### P-023: 副作用（メール送信）の集約はループ末尾で 1 回行う設計にする
同じ個人に対する複数 PDF を 1 通のメール下書きに集約する要件のとき、ループ
内で「既存下書きを探して添付追加」する設計は (a) Gmail API の draft 検索
が必要、(b) 同期化が必要、(c) `get + update` のレース条件 と複雑度が
跳ねる。代わりに **ループ中は (email, person_name, pdf_path) を蓄積する
だけ** にして、**ループ完了後に email 単位でグルーピングして 1 回ずつ
``create_draft`` を呼ぶ** ほうがシンプルで一過性エラーへの耐性も高い。
**Rule**: 副作用の「集約」要件が出たときは、ループ内で外部状態を読み書き
してまとめるのではなく、ローカルバッファに蓄積してループ末で 1 回まとめる
パターンを優先する。一時ファイル（添付 PDF 等）はセッションスコープの
``mkdtemp`` で保持し、集約完了後に ``shutil.rmtree`` で一括削除する。
グループ化キーが存在しない項目（例: メール空）はキー無し扱いでそのまま
個別処理する。実装例: `src/main._create_grouped_drafts_for_run` /
`src/batch_main._create_grouped_drafts_for_batch`。

### P-022: 識別子の意味は「ファイル名上の形式」と「マスター上の概念」を独立に扱え
PR #36 で参加者マスターの A 列を 2 セグメント管理番号 (``xxx-yy``) で
設計したが、PDF ファイル名先頭の管理番号は 3 セグメント (``xxx-yy-z``) で、
両者を文字列マッチングする前提自体が誤りだった。ユーザーの説明上は同じ
「管理番号」だが、運用上の **概念が別物**（PDF 側は提出単位、マスター側は
個人単位）であり、文字列を直接比較する設計は将来必ず破綻する。
**Rule**: 入力データの識別子とマスターデータの識別子が形式違いで存在する
とき、両者が同じ概念かをユーザーに必ず確認する。「先頭 N 文字を切る」
「末尾セグメントを足す」といった文字列加工で繋ぐ設計はサイレント不一致の
温床になり、ヒット率 0% でも気づきにくい（テストはモックで通る、本番で
初めて「メール未登録」が出続けて顕在化する）。本来の解決策は、両者の
**意味的に独立な属性**（医院コード + 個人名 等）で突合すること。
個人名のような自由テキストは強めの正規化（NFKC + 全空白除去 + カナ統一）+
1 文字差ファジー一致（Levenshtein 距離 ≤ 1）で表記揺れを吸収する。
不一致時はサイレント失敗を避けるため宛先空でも下書きを作り、見落としと
誤発送の両方を防ぐ。実装例: `src/sheets_client.lookup_email_by_clinic_and_person`
/ `_normalize_person_name` / `_levenshtein_distance`。

### P-024: 「ラン全体で恒久的に失敗する条件」は per-item fail-soft と分離して即停止せよ（fail-fast）
本番 GHA ラン（164 件）で、途中で Anthropic のクレジット残高が尽き、88 件成功
後の残り 49 件が**全件** `BadRequestError`（`credit balance is too low`）になった。
当時の `main.run` / `batch_main.step4` は各 PDF の例外を一律
`except Exception: stats['error'] += 1; continue` で握りつぶしていたため、
「以降のどの API 呼び出しも必ず失敗する」恒久条件でも 49 回ぶん無駄に
API を叩き、エラーログを乱立させた。per-PDF の fail-soft（1 件固有の失敗で
全体を止めない）は正しいが、それは「リトライ/スキップすれば次は成功し得る」
一過性・item 固有エラーにのみ妥当で、残高切れ・認証(401)・権限(403)のような
**run-wide permanent failure** に適用すると「確実に失敗する処理を N 回繰り返す」
アンチパターンになる。**Rule**: 外部 API を item ループで叩くバッチ処理では、
捕捉した例外を「(a) その item 固有の失敗（→ ログ + continue）」「(b) ラン全体が
継続不能な恒久条件（→ 即停止）」に**必ず型・内容で分類**する。判定は
**例外の型**（`AuthenticationError`/`PermissionDeniedError`）と、汎用 400 の中の
**message 内容**（billing 文言 `credit balance` / `billing` / `purchase credits` 等を
含むか）で行う。billing と無関係な request-specific 400（プロンプト過大など）は
従来通り per-item fail-soft（ラン全体を止めない）。恒久条件は専用例外
（`comment_generator.PermanentRunFailureError`）に正規化し、(1) `generate_comment_with_metadata`
はリトライせず即送出（一過性リトライ tuple に混ぜない）、(2) 呼び出し側ループは
break して残り item を処理しない、(3) 成功済みの成果物 flush と一時ファイル
削除は済ませてから、(4) 例外を再送出して GHA ジョブを**非ゼロ終了**させる
（silent return は「未処理 49 件があるのにワークフローが緑」になり事故）。
注意: `except SomeError` の `SomeError` を**モジュール経由参照**
（`comment_generator.PermanentRunFailureError`）で書くと、テストで
`comment_generator` モジュール全体がモックされたとき `except <MagicMock>` で
`TypeError` になり既存テストを巻き込む。例外クラスは呼び出し側モジュールへ
**直接 import**（`from src.comment_generator import PermanentRunFailureError`）して、
`except` 節がモックに依存しないようにすること。これは堅牢化であり、49 件の
エラー自体の消去にはクレジット追加（請求側対応）が別途必要。実装例:
`src/comment_generator.is_permanent_run_failure` / `PermanentRunFailureError`
/ `permanent_failure_message`、`src/main.run` の `except PermanentRunFailureError`
+ break、Batch は `submit_batch` / `get_batch_status` / `get_batch_results` で
変換し `step2`/`step3` 経由で `run` 外へ伝播。

### P-025: 一過性リトライは「API 呼び出し 1 箇所」だけでなく「その上位ポーリングループ」にも入れよ（多層防御）
本番 GHA ラン（run_id=26811653746, branch=main, 3h22m）で、Batch API への
バッチ送信は成功 67 件投入したが、3 時間ポーリング後の最終 1 回で
`get_batch_status()` 内の `client.messages.batches.retrieve(batch_id)` が
`503 overloaded_error` (`API key validation is temporarily unavailable. Please retry.`)
を返した瞬間、リトライされず即送出され `step3_wait_and_get_results` の `while`
ループを抜けて Traceback。**3 時間ぶんの待機が水の泡**になった。原因は二段:
(a) PR #47 で `_RETRYABLE_API_ERRORS` + `_backoff_seconds` を導入したが、
    `generate_comment_with_metadata` 内でのみ使われており、Batch 系 3 関数
    （`submit_batch` / `get_batch_status` / `get_batch_results`）は
    PR #46 の **恒久エラー変換 except だけ** を持って一過性リトライがなかった。
(b) `step3_wait_and_get_results` のポーリングループ本体も `try/except` 無しで、
    `get_batch_status` が 1 度でも例外を出すと即終了する設計だった。
**Rule**: 長時間ポーリング系の処理では、API 呼び出し 1 箇所のリトライだけに
頼らず、**その上位のループ** にも同じ「一過性は continue / 恒久は即 raise」の
例外耐性を入れる（多層防御）。1 関数のリトライ上限を超えても、ループそのもの
は ``poll_interval`` 待って継続できる設計にしておけば、半日待った状態を 503
1 発で失わなくて済む。判定対象に `503 overloaded_error` も必ず含むこと
（OverloadedError は 529、`InternalServerError` は 5xx の汎用親、両方
`_RETRYABLE_API_ERRORS` に含まれている）。

また、こうした「途中で死ぬ」前提のバッチ処理では、再開可能な永続キー
（Anthropic の場合は `batch_id`、保持期間 29 日）を atomic write で必ず
ディスクへ書き、別 GHA 実行から `--step results --batch-id <id>` で再開できる
経路を残す。バッチ送信は既に課金確定済みなので、再送信すると同じ料金が
再度発生する（=「3 時間+再送 6 時間で結局 9 時間」になる）。実装例:
`src/comment_generator._call_with_retries`（Batch 系 3 関数共通の retry helper）、
`src/batch_main.step3_wait_and_get_results` のループ内 try/except、
`src/batch_main.step2_submit_batch` の `batch_id.txt` atomic write。

### P-028: 「安全のための分離」を再導入するときは、その分離を破る空状態を HARD FAIL で必ず可視化する
F-09（per-folder マスタータブ）は 2026-05-29 に「ユーザーの共有タブ運用と
食い違う」という理由で撤回したが、その後のセミナー数増加で「セミナーごとに
独立した参加者管理」要求が再浮上した。再導入時に同じ事故（タブ未準備のまま
実行 → 医院名フォルダが AI 抽出値・Gmail 下書きが全件宛先空）を防ぐため、
**タブ不在 / 0 件を WARNING で済ませず HARD FAIL（``MasterSheetEmptyError``）
で即停止** にした（自動検出モードは ``master_sheet_strict=True``、プロファイル
モードは ``False`` で後方互換）。**Rule**: 「安全のための分離」（per-seminar /
per-customer 等の物理分離）を導入・再導入するとき、分離先のリソースが
未準備のままで実行できてしまう経路は「サイレント空動作」の温床になる。
最初から HARD FAIL で気づかせる設計にする（WARNING ログは本番運用で
見落とされる、F-05/F-11 補強を経ても見落とされた実績がある）。Batch モードでは
**Anthropic API 投入前**（Step1）にガードして料金の無駄も同時に防ぐ。
Resume パス（``--step results``/``pdfs``）にも保険として同じガードを Step4 で
重ねる（多層防御、P-025 と同じ思想）。``master_sheet_strict`` は
``RunConfig`` のフィールドで、``ProfileConfig`` には無いので ``getattr(profile,
"master_sheet_strict", False)`` の fallback で両モード共存する（後方互換）。
HARD FAIL 時は出力一覧シートに「中止（参加者マスタータブ未準備）」マーカーを
fail-soft で 1 行追記してから例外を送出する（GHA を非ゼロ終了 + シートでも
停止が分かる）。実装例: `src/discover.RunConfig.from_discovered` の
``master_sheet_name=f"参加者マスター({ctx.target_folder_name})"`` /
``master_sheet_strict=True``、`src/run_common.MasterSheetEmptyError` /
``require_non_empty_master``、`src/main.run` と `src/batch_main.step1_prepare` /
``_process_results_and_create_pdfs`` の HARD FAIL 経路。
**改訂（Phase 29, 2026-12-22）**: HARD FAIL の検知点を「最初の書き込みより前の読み取り専用の事前チェック」（`discover.resolve_context` → `sheets_client.list_master_sheet_tabs` の件数付き一覧）に移し、target_folder モードではタブの自動作成と「中止」マーカーの書き込みを廃止した。停止理由は GitHub の実行画面（エラー注記 + Summary）に出す（P-036 / P-037）。本番 9/17 に、自動作成された空タブ（例 `参加者マスター(スパスタ)`）が次の試行の名寄せで選ばれて連鎖停止し、毎回 出力フォルダ・出力タブ・中止行のゴミが残ったため。

### P-029: `max_tokens` は「全フィールド合計の最悪ケース × 言語のトークン密度」で決める（特に可変長フィールドが最後にあるとき）
本番 PDF のコメントが文の途中（「…前頭葉がまだ育っていないから」）で
切れていた。RCA: 1 回の構造化出力（json_schema）で
``clinic_name / person_name / sample_title / comment`` の 4 フィールドを
まとめて生成しており、``CLAUDE_MAX_TOKENS = 1024`` が小さすぎた。``comment``
はスキーマの**最後**のフィールド（プロンプト指定で 200〜350 字）なので、
上限到達時に真っ先に切れる。日本語は 1 文字 ≈ 1〜1.5 トークンと重く、
医院名・氏名・長いタイトル + 350 字のコメントで容易に 1024 を超える。
さらに悪いことに、構造化出力の制約デコードは打ち切られても JSON を閉じる
ため ``_parse_extraction`` は成功し、**半端なコメントが "succeeded" 扱いで
そのまま PDF 化**されていた（``result.result.type`` しか見ておらず
``stop_reason`` を見ていない）。**Rule**: ``max_tokens`` は「出力する全
フィールドを合計した最悪ケースの文字数 × 対象言語のトークン密度」に
**数倍のヘッドルーム**を掛けて決める。可変長フィールド（自由記述コメント等）が
スキーマの最後にあると、上限到達時に最も重要な内容が黙って欠落する。
英語感覚の ``1024`` を日本語の長文生成に流用しない。今回は ``4096``（最悪
ケース ~900 トークンに対し ~4.5 倍）へ引き上げて、正常出力では上限に
当たらないようにした。実装: `src/config.py` の ``CLAUDE_MAX_TOKENS``
（``_build_extraction_request_params`` と ``create_batch_requests`` の
両方が単一定数を参照しているため 1 箇所の変更で通常・Batch 両モードに波及）。

### P-027: .gitignore からエントリを外す変更と `git add -A` を同時に行わない
Phase 17-A で `.gitignore` から `node_modules/` / `dist/` を外した直後に
`git add -A` でコミットしたところ、ディスク上に残っていた node_modules と
dist（約 50 万行）がコミットに混入した（amend で即修正）。ignore されていた
パスは「見えていないだけで存在する」。**Rule**: `.gitignore` のエントリを
削除するときは、(1) 先に該当パスの実体を `rm -rf` で削除（または意図的に
追跡開始するか判断）し、(2) `git status` で staged 対象を確認してから
コミットする。`git add -A` は ignore 解除直後の作業ツリーに対しては
「何が入るか」を必ず目視確認する。コミット直後の `git show --stat` で
意図したファイル数か検算する習慣も有効（今回 357 files changed で気づけた）。

### P-030: 「再実行するだけで続きから動く」を唯一の永続ストアに根拠づけよ（ephemeral 実行環境の復旧設計）
GHA ランナーは ephemeral で、ジョブが kill されるとローカルの状態ファイル（`logs/batch_id.txt` 等）は次の実行に引き継がれない。Batch 投入後に step3/step4 で死んだ場合、再実行の step1 は「Sheets に何も記録されていない」ため全件を**再投入**し、Anthropic への課金が倍増していた（監査で発覚）。復旧手段が「アーティファクトから batch_id を掘り出して手動で `--step results`」しかない設計は、深夜・非エンジニア運用では実質「止まる」のと同じ。**Rule**: ephemeral 環境で長時間ジョブを走らせるシステムは、(1) 課金・副作用が確定するイベント（バッチ投入）を、システムの**唯一の永続ストア**（このプロジェクトでは Google Sheets）に投入直後へ記録し、(2) 実行開始時に「未回収イベント」を検知して**同じコマンドの再実行だけで**回収から自動再開できるようにする。状態は append-only の遷移ログ（投入済み → 回収完了/期限切れ）にすると競合・部分書き込みに強い。記録自体は fail-soft（記録失敗でランを止めない）、回収の完了記録も fail-soft（失敗しても次回再回収 → 出力側の冪等ガードが重複を防ぐ）と、各層の失敗が安全側に倒れるかを 1 つずつ確認すること。

### P-031: 重複判定キーは「その成果物自身」を指せ（親のキーを借りると孤児が恒久ロストする）
添付資料の重複判定を「メイン PDF の管理番号が処理済みか」で行っていたため、(1) メイン処理後に添付だけ後から Drive に追加、(2) メイン記録後・添付コピー前のクラッシュ再実行、のどちらでも添付資料が**恒久にスキップ**され続けた（警告ログは出るが誰も気づかない）。親子関係のある成果物で子の dedup キーに親のキーを使うと、「親だけ完了・子は未完了」という中間状態が「全部完了」と区別できなくなる。**Rule**: 出力の重複判定キーは、その成果物自身の記録（このケースでは出力一覧シートの `【添付資料】<元名>` マーカー）を指すこと。また子の処理が「同一ラン内の親の処理結果」に依存している場合は、親なしでも子を処理できるフォールバック経路（ここでは参加者マスターだけで出力先を解決）を用意し、依存を「最適化」に格下げする。

### P-032: 「item が results に無い」は 1 つの原因ではない — 分岐前に全事象を列挙せよ
`step4_generate_pdfs` は `custom_id not in results` を単一の「missing」原因として扱い、無条件で WARNING + `stats["missing"]` に計上していた。しかし回収実行（`--step results --batch-id` / 自動レジューム）では items が `reconstruct_items_from_drive`（Drive 全メイン PDF の再走査）で作られるため、results に無い item には「今回のバッチに含まれない過去処理済み PDF」「そもそも投入されなかった PDF（管理番号抽出不可等）」「本当に投入されたのに結果が返らなかった PDF」の 3 種類が混在する。単一原因決め打ちの分岐は、回収実行という「入力集合が変わる経路」を通したときに大量の誤報を生んだ（完了マーカー「未取得 N件」が実態と乖離）。**Rule**: 「〜が無い／不在」を検知する分岐を書くとき、その分岐に到達し得る**全ての経路**（正常系だけでなく回収・再構築・fallback 経路も含む）を洗い出し、原因ごとに扱いを分けること。「無い」の意味は呼び出し文脈（どこから来た item か）によって変わり得るので、判定に必要な情報（ここでは「過去処理済みか」「管理番号があるか」）は分岐の**前**に揃えてから多分岐で振り分ける。1 種類の原因のためのログ・カウンタを、性質の異なる 2 種類目の原因にも使い回さない（per-item ログの要否も原因ごとに異なる: 大量発生し得る「過去処理済み」は無言スキップ、稀な「本当の異常」だけ warning）。

### P-033: 共有予算を複数フェーズに分配するときは、フェーズ数ぶん独立に満額を渡さない
`run()` は Batch 結果のポーリング予算 `poll_max_seconds`（GHA 6h に収まるよう既定 5h）を、未回収バッチの自動レジューム（P-030）フェーズと通常の結果取得フェーズの両方に**独立に満額**渡していた。片方だけが走るケースを想定した設計のまま、両方が同一ラン内で直列に走るケース（未回収バッチがあり、かつ新規バッチも投入する）を見落としており、合計待機時間が上位の時間制約（GHA ジョブ timeout）を超えてジョブ kill され得た。**Rule**: 複数フェーズが同じ上位制約（ここでは GHA 6h）を共有するとき、各フェーズに制約の値をコピーして渡すのではなく、呼び出し元が単一の `deadline`（絶対時刻）を 1 つだけ持ち、各フェーズには「その時点で残っている予算」を都度計算して渡す。予算が尽きた後続フェーズは最小フロア値で「安全に諦める」ようにし（0 を渡すと 1 度も試行されずに即失敗するため）、上位の復旧機構（今回は次回実行の自動レジューム）に委ねる。

### P-035: 「記録は誰の分だけ」という仕様確認は、確定後も本番投入まで暫定として扱え
Phase 24 でチーム配布機能を実装する際、「出力一覧シートへの記録は報告者の 1 行のみでよいか」を
明示的に確認しユーザーは "従来どおり報告者のみ" と回答した。しかし本番投入後、Drive フォルダは
全員分正しく生成されたのに「シートを見ると提出者しか分からず不便」と気づき、記録範囲を全員分に
変更してほしいという追加要望が来た。ユーザーの初回回答自体は誤りではなく、**実物を見るまで
気づけなかった要望**だった。**Rule**: 「副作用（フォルダ／ファイル生成）はメンバー全員に広げるが
記録（シート／ログ）は代表者 1 行のみに絞る」という設計は、実データを見た後に「見えないと困る」
気づきが起きやすい典型パターン。可能なら実装時に「記録を絞ると "誰に配ったか" が事後に一覧できなく
なるがよいか」まで踏み込んで確認するか、既存の重複除去パターン（`passthrough_attachment` の
`【添付資料】<元名>` マーカー = 親と同じ管理番号を共有しつつ別行として記録する）を最初から
候補として提示する。今回は同じマーカー方式（`【チーム配布】<実践事例名>`）で対応し、
`get_processed_management_numbers` の重複判定（A 列の値の有無のみ見る）に影響を与えずに
メンバー行を追加できた——**新しい行を追記するだけの変更は、既存の「どのキーで重複判定するか」を
変えない限り安全に増やせる**、という設計余地を覚えておくとよい。

### P-034: リソース解放の finally は「取得直後」から全域を包め（部分カバーの try/finally は無いのと同じ経路がある）
`session_outputs_dir = mkdtemp(...)` に対する `finally: shutil.rmtree(...)` が、関数末尾のドラフト作成呼び出し**だけ**を包んでいた。取得（mkdtemp）と try 開始の間に数百行の処理（メインループ・添付ループ・disk 由来 JSON のパース）があり、その区間の未捕捉例外では rmtree に到達せず一時ディレクトリがリークしていた（GHA は ephemeral で無害だが、Codespaces/ローカルの反復実行で蓄積）。「finally があるから掃除は保証されている」という見た目が、カバー範囲の穴を隠す。**Rule**: リソース（一時ファイル/ディレクトリ・ロック・接続）の解放を finally で保証するときは、**取得の直後**に try を開始し、そのリソースを使う全区間を try 内に収める。途中に「per-item では捕捉されない例外源」（disk 読み込み・フィールドアクセス・外部 API のスナップショット取得）が無いかを、取得〜finally 間の行を列挙して確認する。可能なら with 文（コンテキストマネージャ）で構造的に強制するのが最善だが、既存の大きな関数に後付けする場合は「mkdtemp 直後に try:」の機械的インデントでも同じ保証が得られる。

### P-036: 入力・設定の検証は「最初の書き込み」より前に、読み取りだけで済ませよ（失敗した試行にゴミを残さない）
本番 9/17、参加者マスタータブが見つからない実行が 8 回連続で停止した。原因の連鎖: (1) 該当タブが無いと `read_master_records` が空タブを自動作成してから停止、(2) その前に出力フォルダ・出力タブ・「中止」行も作成済み、(3) 運用者が入力フォルダ名を変えて再試行するたびに新しいゴミが増え、(4) 自動作成された空タブ `参加者マスター(スパスタ)` が次の試行（`スパスタ育成塾`）の最長一致で選ばれて再び停止。エラー文には「どのタブがあるか」が出ないため、運用者は推測でフォルダ名を変え続けた。**Rule**: 実行を止め得る検証（入力フォルダ・マスタータブの有無と件数・Secret・API キー）は、Drive/Sheets への最初の書き込みより前に読み取り専用で行う。検証の失敗経路でリソースを自動作成しない（作られた空の資源は後の名寄せ・存在チェックに「正解」として拾われる）。停止メッセージには「何があるか（候補の一覧と件数）・決まり・直し方・やらなくてよいこと（例: フォルダ名を変える必要はない）」を入れる。実装例: `discover.resolve_context`（入力フォルダ → マスター件数チェック → 出力フォルダ作成の順）、`discover._format_master_error`、`read_master_records(create_if_missing=False)`。

### P-037: 運用者が直せる停止は型で分け、実行画面に出せ（緑の 0 件・生の Traceback のどちらにもしない）
Google フォームの URL を target_folder に貼った実行は ValueError の Traceback で終わり、PDF が 0 件のフォルダでの実行は「成功 0 件」の緑で終わった。どちらも運用者には何をすればよいか分からない。一方でコードのバグまで丁寧な文面で包むと、開発担当が原因を追えなくなる。**Rule**: 運用者・管理者が直せる既知の停止は専用の例外型（`errors.OperatorError` / `OperatorInputError`）で送出し、エントリポイントの境界（`run_common.fatal_errors_reported`）で「何が起きたか + 何をすればよいか」をログ・`::error` 注記・ジョブ Summary に出して終了コード 1 にする（Traceback なし）。想定外の例外は型名だけ表示して従来どおり再送出（Traceback を残す）。「処理対象 0 件」のように成功扱いでも見落とすと困る状態は `::warning` で目立たせる。`run()` 自体は生の例外を投げたままにして、テストや他の呼び出し側の契約を変えない。

### P-038: 識別キーの抽出は「トークン全体」を読み、実データの全形状で検証せよ
`extract_management_number` の正規表現 `^(\d{3,5})-\d{2}(?:-\d)?` は 3 つ目の数字を 1 桁しか読まず、`256-04-03` と `256-04-08` を同じ `256-04-0` と判定していた。本番 2,503 ファイル名の実測で 28% が誤ったキー、23.5% が他ファイルと衝突（増分実行で未処理 PDF が「処理済み」として黙ってスキップされ得る）。テストは切り詰めを「仕様」として固定していた。**Rule**: ID の抽出は区切りまでのトークン全体を読む（`(?:-\d+)*(?!\d)` のように途中で止まれない形にし、途中で切れるなら空 = 目に見えるスキップにする）。実装したら本番の実ファイル名の全形状（桁数・セグメント数の分布）に当てて、衝突数を数えてから出す。キーの形式を変えるときは、旧形式で記録済みのデータの解釈（ここでは G 列「元ファイル名」で新旧を判定し、旧形式の行は旧ルールで照合）を同時に設計する。

### P-039: ライブラリの再試行は「方針」ではない — 乗り切るべき障害の長さから時間予算を決め、1 か所で持て
本番 8/27、Sheets の約 12.5 分の障害で、Drive 保存済みの 2 件が「エラー」になった。`googleapiclient` の `num_retries=5` は 60 秒タイムアウト × 6 回 + 最大 62 秒の待機（約 7 分）で諦め、HTTP 409（ABORTED）はそもそも再試行しない。さらにライブラリのログは NullHandler で捨てられ、6 分 47 秒の無音の後に失敗だけが出た。**Rule**: 再試行は「何回」ではなく「どれだけの時間の障害を吸収するか」で決め、呼び出しを 1 か所（`sheets_client._execute`）に集めてそこだけが再試行を持つ（入れ子にしない）。一過性/恒久の分類は状態コードと例外型を明示的に列挙してテストで固定する（409/408/429/5xx/回数制限の 403/タイムアウト/接続断は一過性、認証切れ・権限・400/404 は即停止）。再試行のたびにログを出す。書き込みのスロットル（P-023 の 28 回/60 秒）は再試行の各試行にも適用する。

### P-040: 構造化出力でも、入力中の引用符はフィールドをずらす — 入力側で無害化し、出力側はゲートで止めよ
タイトルに `"…"` / `“…”` を含む PDF で、AI の構造化出力（json_schema）が sample_title をその引用符の手前で終え、引用句をそのまま comment として返した（コメント欄が「食べる力」など 2〜26 字）。Phase 23 の品質チェックは「警告のみ・このまま PDF 化」だったため、保存期間内のログだけでも 12 件の壊れたコメントと 17 件の途切れたタイトルが「成功」として出荷されていた。**Rule**: 制約付きデコードでも、入力に紛れた区切り文字（引用符）は出力のフィールド境界を壊し得る。モデルに渡す前に入力側で無害化する（ダブルクォートを「」へ）。出力の品質チェックは警告で済ませず、使えない出力（短すぎる・stop_reason が max_tokens/refusal）は同期なら再試行、Batch なら失敗扱いにして再生成経路へ回す。「品質ゲートを警告のみにする」判断は、警告を誰が見て何をするかが決まっていない限り出荷と同じ。

### P-041: 本番を上流リリースの「最初の利用者」にしない — ロックは CI で検証してから本番へ
`requirements.txt` が `>=` のみだったため、本番の各実行が「その日の最新版」をインストールしていた（Phase 28 の作業中に anthropic 1.0.0 が公開され、messages.create の temperature 引数が型から消えて型チェックが落ちた。上限を付けるまでは、本番も次の実行でその未検証の版を入れる状態だった）。GitHub Actions も Node.js 20 の廃止警告が毎回出ていた。**Rule**: 本番が入れる依存は CI で検証済みの完全固定ロック（`constraints.txt`、`requirements.txt` 先頭の `-c` で全インストール経路に適用）に限る。更新は月次/手動の候補生成（CI の deps-refresh ジョブがテスト + 型チェックを通した候補を成果物に出す）→ 人が PR で採用、の順にする。ロックと実際のインストール結果の一致を CI で検査する（`scripts/constraints_lock.py check`）。

### P-042: 推測で埋めるフォールバックは誤配置を生む — 確定できなければ「保留」にして理由を出せ
添付資料（`X-1`, `X-2`…）の出力先を「メインと同じ管理番号」で探して見つからないとき、旧コードは参加者マスター（PDF とは別の番号体系）から人を推測していた。11/6 の実行で 188 件が「エラー」、推測でコピーされた 4 件が別人・別名のフォルダに入った。**Rule**: 出力先・宛先のように間違えると他人に見える副作用は、確定できる根拠（今回処理したメイン → 記録済みのメイン行）だけで決め、確定できなければエラーでも推測でもなく「保留」として理由と対処をログに出す（`run_common.resolve_attachment_case` / `log_attachment_pending`）。旧形式（切り詰められたキー）のデータを根拠に使うときは「その行が本当にその対象のものだ」と言える条件（メイン PDF が入力フォルダにあり、同じ短縮キーの他ファイルが無く、行の出力先が一致）を満たすときに限る（`PreFixRowTrust`）。

### P-043: 副作用のための照合は、その副作用のスイッチで止めよ（不要な警告は本物の警告を埋もれさせる）
Gmail 下書きを OFF で運用しているのに、メール宛先の照合はアップロードのたびに実行され、宛先照合の WARNING が保存期間内のログだけで 146 件（多い回で 1 実行 104 件）出ていた。pdfminer の内部警告（FontBBox）も多い回で 1 実行約 9,200 行に達していた。**Rule**: ある副作用（下書き作成）のためだけの照合・収集は、その副作用のスイッチ（`ENABLE_GMAIL_DRAFTS`）で入口から止める（`collect_draft_item` の先頭で return）。サードパーティの既知の無害な警告はロガー単位で抑える（`logging.getLogger("pdfminer").setLevel(logging.ERROR)`）。運用者が読むログには、運用者が行動すべき行だけを残す。

### P-044: 人が付けるファイル名のマーカーは、正規化してから照合せよ — 本番の実ファイル名で網羅を確かめる
チーム事例の判定（`チーム実践_` / `チームMTG_` の部分一致）が完全一致だったため、本番 11/6 の `チームMTG _…`（「_」の前に空白）6 件がチーム事例と認識されず、チーム全員への配布が漏れていた。エラーにも警告にもならない「静かな取りこぼし」で、ログのファイル名を集計するまで誰も気づけなかった。**Rule**: 運用者が手で付けるファイル名・フォルダ名に対する判定は、名前の比較と同じく `normalize_name_for_match`（NFKC + 空白除去、P-009）を通してから行う。判定ロジックを追加・変更したら、保存期間内の本番ログからその種のファイル名を全件抜き出して（`grep -oE` で集計）、全変種が意図どおり判定されることを確かめる。

### P-045: 回収・再実行の経路は、副作用ごとに「永続側の記録」で冪等にせよ（作り直したキューは同じ副作用を何度でも再生する）
Batch の回収（Drive 再走査で item・添付資料の予約を作り直す）と `--step pdfs` の再実行は、添付資料のコピーを予約ファイル（`batch_attachments.json`）どおりに毎回やり直していた。Drive は同名ファイルのスキップで重複しないが、出力一覧には【添付資料】行が実行のたびに追記され、成功件数も水増しされた（独立レビューが再現テストで検出）。メインは CB-3（記録済みの管理番号のスナップショット）で守られていたのに、添付資料だけ守られていなかった。**Rule**: 処理の対象を作り直せる経路（回収・ステップ単位の再実行・旧版のファイルの読み戻し）を足したら、その経路が再生する副作用（Drive への保存・シートへの記録・下書き）を 1 つずつ列挙し、それぞれが「永続側に記録済みか」で冪等になっているかを確かめる。メモリ上のキューや予約ファイルは何度でも同じ内容を返すので、冪等性の根拠にならない（`_process_attachments` は出力一覧の `【添付資料】<元名>` を見てスキップする）。判定に使うスナップショットは最初の書き込みより前に読む（読み取りの失敗で記録の途中に止まらない）。

### P-046: 止めるべき失敗の扱いは、モード・ループをまたいで揃えよ — 課金を左右する状態の読み取りは「読めなければ止める」
Google の OAuth トークン失効（`RefreshError`）は、通常モードではラン停止（P-024）にしていたが、Batch の Step4 は 1 件ずつの `except Exception` で握りつぶしていた。その結果、実行は緑で終わってバッチを「回収完了」にしてしまい、次回の実行が全件を Batch に投入し直す（二重課金）経路が残っていた。同じく `_バッチ管理` タブの読み取り失敗を「未回収なし」とみなして続ける fail-soft も、未回収バッチの item を投入し直す経路だった。**Rule**: ある失敗を「ラン停止」と決めたら、その操作を行う全モード・全ループ（メインの PDF、添付資料、下書き、回収）で同じ扱いにし、`except Exception` の手前に専用の except を置く（`run_common.google_auth_halt` を両モードで共用）。停止の前に「中止」マーカーを書き、完了の記録（`_mark_batches_done`）には進まない。課金や重複の判断に使う状態（未回収バッチ・記録済みキー）の読み取りは fail-soft にせず、読めなければ止める（再実行で安全に続きから処理できる）。

### P-047: 同じ表の「行の判定」と「範囲の組み立て」は 1 か所に — 一部だけ直した複製は、直していない側から壊れる
出力一覧から「メイン実践事例の行」を読む関数が 2 つあり、記録済みメインの出力先（`get_recorded_main_destinations`）は添付資料・チーム配布・完了マーカーの行を除いていたが、修正前の形式の行の判定（`get_legacy_management_numbers`）は除いていなかった。修正前の添付資料の行（A 列が添付資料自身の短い番号）が数えられ、旧ルールで同じ番号になる未処理のメインが処理済みと判定されて永久にスキップされ得た。範囲の組み立ても同じで、参加者マスターの事前チェックだけがタブ名を引用符で囲み（`_a1`）、ほかの範囲（出力一覧・医院/チームの URL 一覧・参加者マスターの本読み込みなど）は囲んでいなかったため、`'` や `!` を含むタブは事前チェックを通った後の読み書きで HTTP 400 になった（独立レビューが再現テストで検出）。**Rule**: 同じ表から同じ種類の行を読む関数が複数あるなら、行の判定は 1 つの述語（`_is_main_row`）にして共有する。API に渡す文字列（範囲・クエリ）は組み立て関数（`_range`）を 1 つにし、`f"{name}!A:G"` のような直書きを残さない。一方だけ直す修正をしたら、同じ規則の複製を grep で探して全部を同じ関数に寄せる。

## Session Log
- **2026-07-06**: Phase 24 — チーム事例の全員配布。ユーザー要望「チーム実践事例・チームMTG実践レポートはチーム全員のフォルダに保存したいが、ファイル名から所属チームを判別できない」→ 参加者マスターに F 列「所属チーム」を追加し、ファイル名冒頭の管理番号 ↔ A 列で報告者行を特定 → F 列の同値行全員へ配布する設計（ユーザー確定: マーカーは `チーム実践_`/`チームMTG_` 部分一致、シート記録は報告者 1 行のみ、Gmail は報告者のみ）。実装: `MasterRecord.team` は**末尾 default 付きフィールド**で追加（既存テストは全てキーワード構築＝無修正互換）、既存 5 列タブは `_ensure_sheet_with_header` がヘッダー非空なら書き換えない仕様のためそのまま共存。配布ヘルパー `distribute_team_copies` は (1) 報告者自身を除外（直前に既存フローがアップロード済み）、(2) **メンバーへの失敗は fail-soft にせず raise 伝播**（per-item error → シート未記録 → 再実行で配布やり直し。fail-soft だと「一部メンバー欠落のままシート記録済み＝恒久欠落」で P-031 の再演になる）、(3) 呼び出し位置は **`append_output_record` より前**（配布 → 記録の順序が復旧可能性の要）。e2e テストは `append_output_record` の side_effect で「記録時点で upload が 3 回済んでいる」を probe する方式で順序契約を機械検証（mock_calls の事後比較より頑健）。チーム名比較は normalize_name_for_match（P-009）。pytest 745 → 767 件 / mypy clean。
- **2026-07-06**: Phase 23 PR-4+PR-5 — 承認済み計画の最終 2 項目（PR #62 マージ後、小粒 2 件のため独立コミットで 1 PR に同梱）。(PR-4) workflow_dispatch の step choice に prepare/submit/pdfs を追加し、batch-orchestrator の 4 分割運用（GHA 6h を跨ぐ 1000 件実行）を UI から実行可能に（logs/ アーティファクトの手動復元が前提の上級操作と description に明記）。poll_max_minutes 入力（既定 300）を新設し --poll-max-minutes に配線（Batch モードのみ、src.main には無い引数のため分岐）。step=all の既存経路は完全不変。(PR-5) `utils.mask_name`（先頭 1 文字 + ＊、mask_email と同じ思想）を新設し、氏名・医院名を平文出力する全ログを grep 棚卸しでマスク: comment_generator 抽出/Batch 結果ログ、main・batch_main 完了ログ、run_common（医院名解決・下書き蓄積・25MB 分割・添付コピー・マスター解決）、gmail_client 下書き作成ログ、sheets_client（出力一覧追記・個人名 lookup 系 6 箇所）。**境界の判断**: マスクはログ専用。シート・出力ファイル名・Drive フォルダ名は業務データそのものなので平文のまま（伏せると成果物が壊れる）。Drive のフォルダ操作ログ（`医院フォルダ新規作成 (001_山田歯科)` 等）も P-019 の重複調査・運用デバッグに必須のため対象外とし、docstring に明記。既存テスト 2 件（fallback 警告に生医院名を期待）をマスク期待値 + `assertNotIn(生名)` に更新。pytest 740 件 pass / mypy clean。
- **2026-07-06**: Phase 23 PR-2 — 処理速度 3 件（PR #61 マージ後、計画の最終実装フェーズ）。(2a) step1 並列ダウンロード: ループ本体を `_prepare_one_target`（status タグ付き結果を返すワーカー、共有状態に触れない）+ `_consume_prepare_outcome`（メインスレッドの集計）に分離し、workers>1 で `ThreadPoolExecutor` + **`executor.map`（投入順 yield）** により items の順序を targets 順で決定論化（`plan_batch_chunks` のチャンク境界が再走でも安定）。既定 `STEP1_DOWNLOAD_WORKERS=1` はコードパスごと従来の逐次実行を温存し、本番 GHA だけ yml の env で 4 並列（退路 = env を 1 に戻すだけ）。RefreshError は fail-fast 伝播 + `shutdown(cancel_futures=True)`。(2b) Drive/Sheets サービスの thread-local キャッシュ: `build()`+認証+初回トークンリフレッシュ（数百ms×従来は呼び出しごと、1000件で2000回超）をプロセス/スレッドごと 1 回に。`get_*_service()` 自体は不変でテストのパッチ先を維持し、モジュール内の直呼び箇所だけ `_cached_*_service()` に置換。conftest の autouse に reset を追加（テスト間の mock サービスリーク防止）。**置換スクリプトの落とし穴**: 挿入したキャッシュ関数自身の内部の `get_sheets_service()` 呼び出しまで一括置換が書き換えて無限再帰になった（挿入→置換の順序で自分も対象になる）。一括置換は「挿入後のファイルに置換対象が何個あるべきか」を assert してから流すこと。(2c) `read_master_records` のプロセス内メモ化（key=(spreadsheet_id, sheet_name)）で step1 strict ガード + step4 の二重読みを解消。空結果も**同一オブジェクト**でキャッシュ（`assertIs` の同一性契約。別リテラルを返すと「キャッシュした」ことにならない）。pytest 725 → 740 件 / mypy clean。
- **2026-07-06**: Phase 23 PR-6 — 長時間ハードニング 3 件（PR #60 マージ後）。(6a) 一時ディレクトリ掃除の全域化: main.run / batch step4 の `finally: rmtree` がドラフト作成呼び出しだけを包んでおり、mkdtemp〜添付ループの未ガード区間（disk 由来 JSON パース・meta フィールドアクセス・get_recorded_attachment_names の Sheets 例外等）の例外でリークしていた。mkdtemp 直後からの try/finally に全域化（アンカーベースの機械変換で ~200 行をインデント、成功時挙動は完全同一、P-034）。(6b) 防御的パース: 回収経路で disk から読む `batch_results.json` の旧形式/手編集で `meta["comment"]` 等が KeyError → 未ガード区間でラン全体が死んでいたのを `.get` + 空 comment の per-item エラー化に。壊れた `batch_attachments.json` は生 Traceback ではなく「削除するか --step prepare を再実行」の復旧手順つき RuntimeError に（P-001）。(6c) ドラフト OFF 時のディスク逐次解放: `ENABLE_GMAIL_DRAFTS=false` でも全結合 PDF を最後まで保持していたのを、アップロード成功直後にサブディレクトリ即削除（ON は従来通り集約添付まで保持、回帰テストで固定）。**テストの落とし穴**: `src.batch_main.tempfile.mkdtemp` を無条件 return_value でパッチすると、ループ内の `tempfile.TemporaryDirectory`（内部で mkdtemp を呼ぶ）まで同じパスを返し、その exit がセッションディレクトリを削除してしまう → prefix で選別して本物に委譲する selective fake が必要だった。事前検証で「問題なし」確定: ログローテ（100MB×5世代・多重ハンドラガード）/ logs/ 全ファイル上書き型 / キャッシュ有界 / メモリ（1000件で~115MB）。pytest 719 → 725 件 / mypy clean。
- **2026-07-04**: Phase 23 PR-3 — 出力品質 2 件（PR #59 マージ後、承認済み計画の続き）。(3a) コメント品質ガード: `_parse_extraction` に keyword-only の `context` 引数を追加し（既存呼び出しは位置1引数で後方互換）、固有名詞スクラブ前後の文字数を計測。短縮時は INFO（`raw→scrubbed 文字数 + context`）、scrub 後 0<len<100 字は WARNING で可視化（P-001）。**warning-only の設計判断**: Batch で失敗化すると failed_ids → シート未記録 → 次ラン再投入 → 恒久再投入ループ（毎回課金）のリスクがあり、塞ぐには失敗管理番号の永続化が必要になるため見送り（docstring に明記）。「短いコメントは failed_ids に入れない」契約テストを追加。(3b) PDF レイアウト: じっせん君画像のジオメトリ（35mm角・下端+10mm）をモジュール定数に昇格し、本文描画下限を `box_y+40mm` 固定値から `画像帯上端+5mm クリアランス` の導出値（=50mm 相当）に変更。旧実装は満幅の最下行（baseline 65mm）が画像帯（45〜70mm... 正しくは 10〜45mm 帯の上端 70mm 換算）に食い込み得た。pdfplumber で全文字の y0 > 画像帯上端を機械検証する end-to-end テストを追加（描画可能行数 24→23 行、350字+段落は 15 行で収容力維持を回帰テストで担保）。pytest 712 → 719 件 / mypy clean。
- **2026-07-02**: Phase 23 PR-1 — 正確性バグ 3 件を修正（速度×品質改善計画の第1弾、コアのみ・Gmail/コスト系はスコープ外）。6レンズ監査(Explore)+実装設計(Plan)で確度検証済みの計画から実装。(1a) 回収実行（`--step results --batch-id` / 自動レジューム）で items が `reconstruct_items_from_drive`（Drive 全メイン PDF 再走査）から作られるため、過去処理済み PDF が results に無いだけで「コメント未取得」WARNING + missing 計上される誤報を修正。ループ先頭で mgmt_num を先に抽出し、results 無し時を「処理済み(無言skip)/管理番号抽出不可(info)/真のmissing(warning)」の3分岐に整理（P-032）。(1b) `_resume_open_batches` と `_collect_results_for_batches` が各々 poll_max_seconds を満額（既定5h）消費すると合計で GHA 6h を超えてジョブ kill され得た問題を、run() が単一 deadline を持ち `_remaining_seconds()` で残量を都度計算する方式に修正（P-033、フロア60秒）。(1c) `get_open_batch_ids` の重複除去が list+`not in`（線形探索）で `_バッチ管理` タブ肥大時に O(n²) だったのを挿入順保持 dict に置換（挙動不変）。pytest 704 → 712 件（+8）、mypy clean。既存テストは無傷（missing/skip_already_processed の既存契約・CB-3 添付ロスト防止経路は全て保全）。P-032 / P-033 を追加。
- **2026-07-02**: Phase 22 — 大量PDF運用の耐障害監査と修復（エージェントチーム監査）。ユーザー要件「1000 件規模の本番運用で止まらないこと」。6 レンズ（Batch スケール限界 / Google quota / クラッシュ復旧 / 長時間ラン / 直近リグレッション / リソース枯渇）の並列監査エージェント + 敵対的検証で 25 候補 → コード精読で確認できた問題を修復。**修復内容**: (A) 新規 0 件で `batch_id.txt` FileNotFoundError → 赤ラン（増分運用の定常ケースがクラッシュ）を正常終了に。(B) `submit_batch` の 256MB/バッチ上限ガード無し → `plan_batch_chunks`（純関数、ensure_ascii エスケープ後サイズで見積り）で自動分割・複数バッチ送信・`batch_id.txt` は 1 行 1 ID・`--batch-id` カンマ区切り対応。(C) pdf_text 10 万文字上限（コンテキスト超過 → 毎ラン再投入・再失敗ループの防止）。(D) バッチ状態を Sheets `_バッチ管理` タブに永続化し、`step=all` 再実行が未回収バッチを自動回収（再投入・二重課金防止、P-030）。(E) Gmail `create_draft` に指数バックオフ 5 試行 + `num_retries`。(F) 添付合計 17MB 超の下書きを自動分割（Gmail 25MB 上限の恒久失敗防止）。(G) 添付資料の dedup をマーカーベース + マスター単独ルーティングに（恒久ロスト防止、P-031）。(H) 通常モードに時間バジェット（既定 320 分、GHA 6h kill による成果物ロスト防止）。(I) `_ensure_sheet_with_header` のプロセス内キャッシュ（1000 行で read 2000 回超 → read quota 429 ストームの防止）。(J) Drive フォルダ解決のラン内キャッシュ（数千回の冗長全走査を削減）。(K) Sheets throttle 50→28/分（2 ラン同時でも合算 56 < 60）。(L) RefreshError の fail-fast + step1 全件失敗の loud 停止。(M) step3 ポーリング既定 5h（GHA 6h と整合、タイムアウト時は自動レジュームに引き継ぎ）。(N) artifact 名に run_attempt（re-run 時の 409 防止）。(R) マスタータブ名寄せの NFKC 正規化。(S) pdf_creator 切り捨て時の loud 警告。pytest 633 → 704 件 / mypy clean。**教訓**: 監査は「複数レンズの独立エージェント + 収束（同じ問題に複数レンズが到達）を確信度シグナルに使う」のが有効だった。P-030 / P-031 を追加。
- **2026-06-26**: 参加者マスタータブの名寄せ（フォルダ名がセミナー名を含めば自動対応）。ユーザー要望: 入力フォルダを年度・期ごとに分けつつ (例 `新人育成塾_2026_Q1`)、参加者マスターはセミナー単位 1 枚 (`参加者マスター(新人育成塾)`) で運用したい。実装: ``sheets_client.list_master_sheet_tabs`` で ``参加者マスター(...)`` 形式の既存タブを列挙し、``discover.resolve_master_sheet_name`` (純関数) で部分一致 + 最長一致でマッチング (例: フォルダ ``新人育成塾_2026_Q1`` × タブ ``参加者マスター(新人育成塾)`` → 後者を参照)。マッチなしは ``参加者マスター(<folder>)`` を fallback として返し、後段の HARD FAIL (P-028 / ``master_sheet_strict=True``) で運用者に通知。``DiscoveredContext`` に ``master_sheet_name`` フィールドを追加して ``resolve_context`` 内で確定させ、``RunConfig.from_discovered`` はそれを使う設計に再構成。Sheets API の metadata 取得失敗は致命扱いせず fallback に倒す（``try/except`` で WARNING のみ、HARD FAIL は後段が引き受ける）。pytest 617 → 633 件 (resolve_master_sheet_name 8 / resolve_context 結合 4 / list_master_sheet_tabs 4)、mypy clean。設計判断: (1) 純関数 ``resolve_master_sheet_name`` と API 呼び出し ``list_master_sheet_tabs`` を分離してテスト容易性確保、(2) 同長マッチは max() で決定論的（再走でも同じ結果）、(3) 不正形式タブ (``参加者マスター`` 括弧なし、``参加者マスター()`` 空セミナー) は無視して誤マッチを防ぐ。
- **2026-06-26**: コメント PDF の改行を「文脈の切れ目」で入るようにした。問題: コメントが 1 段落のべた書きで、PDF 描画側 (`_wrap_text`) は機械的な幅オーバー折り返ししかしていなかったため、句読点が行頭に来る（行頭禁則違反）/ 文脈の区切りが視覚的に分からない、という読みにくさがあった。文脈判定は描画側（reportlab）では原理的に不可能なので、**生成側（SYSTEM_PROMPT）に「文脈の切れ目で `\n` を挿入する」指示を追加**し、Claude に段落分けされた状態で返してもらう設計に。PDF 描画側は元々 `text.split("\n")` で段落を独立処理する仕組みだったため、プロンプトの追加だけで段落分けが反映される。落とし穴: プロンプト本文に `\n` と書くと Python 文字列リテラルで LF として解釈されて Claude には改行が届くだけになり「`\n` というリテラル文字を入れろ」という指示にならない → `\\n` でエスケープして Claude に文字 `\n` として見せる必要があった（リテラル文字列の二重解釈の罠）。同時に補助対応として `_wrap_text` に行頭禁則処理（「、」「。」「！」「？」「）」等 14 文字を frozenset で持ち、次行頭に来そうな場合は前行末尾にぶら下げ）を追加。テスト 610 → 617 件（行頭禁則 5 件 + 段落区切り 2 件 + 連続改行 1 件 + プロンプト指示の存在検証 1 件、ベースから -1 件は既存 placeholder 統合）、mypy clean。
- **2026-06-26**: テーマ別プロンプトの分岐を撤廃し、じっせん実践事例プロンプト（``SYSTEM_PROMPT``）に統一。ユーザー方針「じっせんのプロンプトを共通とし、その他に分岐する設定はなしにする」。``src/comment_generator.py`` から ``extract_theme`` / ``get_system_prompt`` / ``READING_SYSTEM_PROMPT`` / ``LIG_REPORT_SYSTEM_PROMPT`` / ``PARTNER_SYSTEM_PROMPT`` / ``TEAM_MTG_SYSTEM_PROMPT`` / ``_KNOWN_THEMES`` / ``_THEME_PROMPTS`` / ``_PRACTICE_PRAISE_HEAD/TAIL`` / 各テーマ別 ``_EXAMPLES`` を削除（約 100 行のプロンプト定数 + 50 行のロジック削減）。通常モード（``generate_comment_with_metadata``）と Batch モード（``create_batch_requests``）の両方で system プロンプトを ``SYSTEM_PROMPT`` 固定。「テーマ判定」ログも削除。テスト側は 6 テーマ判定クラス（``TestExtractTheme`` / ``TestGetSystemPrompt`` / ``TestReadingSystemPrompt`` / ``TestPracticePraisePrompts`` / ``TestExtractionRequestParamsUsesProvidedPrompt`` / ``TestCreateBatchRequestsPicksThemePerItem``）を削除し、「ファイル名に関わらず常に SYSTEM_PROMPT が使われる」検証 1 クラス（2 ケース）に置換。pytest 638 → 610 件 / mypy clean。Phase 17-E（プロンプト共通化の保留事項）も同時に解消（分岐自体を撤廃したので共通化問題が消滅）。
- **2026-06-24**: 本番コメントが文の途中で切れる事象を修正（P-029）。出力 PDF のコメントが「…前頭葉がまだ育っていないから」で途切れていた。RCA: 構造化出力 4 フィールド（clinic_name / person_name / sample_title / comment）を 1 回で生成する設計で ``CLAUDE_MAX_TOKENS = 1024`` が小さく、スキーマ最後の comment（200〜350 字）が日本語のトークン密度で上限に当たり切れていた。制約デコードが JSON を閉じるため "succeeded" のまま半端コメントが PDF 化されていた。レンダリング側（``pdf_creator`` の改ページ break）は、テキストがページ上部で終わり下に余白が残る＝ループが ``wrapped_lines`` を使い切って終了しており無関係と切り分け。対応はユーザー要望により「そもそも上限に当たらないようにする」一点に絞り、``CLAUDE_MAX_TOKENS`` を 1024 → 4096 へ引き上げ（``stop_reason == "max_tokens"`` ガードは付けない方針）。単一定数を通常モード（``_build_extraction_request_params``）と Batch モード（``create_batch_requests``）の両方が参照しているため 1 箇所の変更で両経路に波及。既存テストは max_tokens 値をハードコードしていないため 638 件維持・mypy clean。reporter: ユーザー（本番 PDF のスクショ）。
- **2026-06-24**: 参加者マスタータブをセミナーごとに分離 + 空タブ HARD FAIL（P-028）。target_folder モード（フォルダ自動検出）で ``RunConfig.from_discovered`` の ``master_sheet_name`` 派生を共有 ``参加者マスター`` から ``f"参加者マスター({target_folder_name})"`` に変更し（例: 入力フォルダ ``新人育成塾`` → タブ ``参加者マスター(新人育成塾)``）、セミナーごとに独立した参加者管理を実現。同時に ``RunConfig`` に ``master_sheet_strict: bool`` フィールドを追加し自動検出モードでは ``True``、プロファイルモードでは ``False`` で後方互換。``src/run_common.MasterSheetEmptyError`` + ``require_non_empty_master`` ヘルパーを新設し、target_folder モードでタブ不在 / 0 件のとき PDF 処理ループに入る前に HARD FAIL → 出力一覧シートに「中止（参加者マスタータブ未準備）」マーカーを fail-soft で追記 → 例外再送出で GHA 非ゼロ終了。Batch モードは Step1 開始時に Anthropic API 投入前のガードを入れ、Step4 にも resume パスの保険として重ねる（多層防御、P-025 同思想）。pytest 629 → 638 件（HARD FAIL 検証 4 件 + 後方互換検証 1 件 + run_common 単体 3 件 + smoke 修正 1 件）、mypy clean。F-09 撤回（2026-05-29）の理由「ユーザー運用と食い違う」は HARD FAIL で「気づけない事故」を排除することで解消。
- **2026-06-11**: Phase 17 一掃リファクタリング（A〜C）。(A) 初期スキャフォールド由来の TypeScript 一式（src/*.ts, tests/*.test.ts, tsconfig, package.json, CI の typescript-tests ジョブ）を削除。本番経路（python -m src.batch_main / src.main）からの参照ゼロ・実装はモックのみであることを調査で確定してから削除し、CLAUDE.md の Project Overview / Build & Test を Python 実態に更新。(B) 完全デッドコードの src/matcher.py + test_matcher.py を削除（本体コードから呼び出しゼロ、AI 抽出への置き換えで不要化済み）。(C) main / batch_main の二重実装（PDF 分類 / デデュープ / 医院名標準化 / 医院フォルダ記録 / 下書き蓄積・集約 / 完了マーカー / 添付資料パススルー、計 476 行）を src/run_common.py へ単一実装として集約。依存モジュールは注入方式にして既存テストのモジュール属性パッチを維持し、629 テスト無修正で全パス。外部挙動不変。P-027 を追加。
- **2026-03-16**: Project initialized with workflow orchestration architecture.
- **2026-05-01**: Added 5-agent team and 3 deterministic check scripts to handle 1000+ PDF scale. Each agent owns one of the failure modes in P-001 through P-005. See `tasks/todo.md` Phase 6 for the standard operating sequence.
- **2026-05-03**: Diagnosed `storageQuotaExceeded` regression after PR #8. Root cause was that service accounts cannot own files in My Drive (quota = 0). Fix: route Drive writes through OAuth user token (`GOOGLE_OAUTH_TOKEN_JSON`, falls back to legacy `GMAIL_TOKEN_JSON`). Sheets writes left on service-account auth (no quota issue there).
- **2026-05-17**: QA キャンペーン Phase 2 で発見された 3 バグを修正（HIGH: Drive ページング漏れ / MEDIUM: ファイル名 255 バイト超過 / LOW: `.pdf.pdf` 二重拡張子）。 P-010 / P-011 / P-012 を追加。横断 grep で同根の他箇所は検出されず（list_pdfs は既に正しいループ実装、ファイル名生成箇所は make_output_filename のみ）。テスト 261 → 265 件 / skip 3 → 0 件。
- **2026-05-17**: フォルダ自動検出モードを追加（`src/discover.py` + `--target-folder` 引数）。Convention over Configuration の方針で、Drive のサブフォルダを作るだけで新セミナーに対応可能。必要な Secret は `DRIVE_INPUT_ROOT` / `DRIVE_OUTPUT_ROOT` の 2 つだけで、新セミナー追加時の YAML/Secret/workflow 編集が不要に。既存の `--profile` モードは完全に後方互換維持。P-013 を追加。テスト 265 → 309 件（discover.py 単体 20 件、main/batch_main 拡張 9 件、integration smoke 6 件、profile mode regression 3 件、その他境界 6 件）。
- **2026-05-21**: 管理番号を自動採番からファイル名抽出に変更。実践事例 PDF のファイル名先頭に既存の管理番号（`NNN-NN-N` 形式）が埋め込まれていたため、自動採番（二重管理になる）を廃止し `src/utils.extract_management_number` で抽出する方式に。dead code（`sheets_client.get_max_management_number` / 全 `management_number_prefix` フィールド / `profiles/*.yaml` の prefix 行）を完全削除。全モード（`--profile` / `--target-folder`）共通でファイル名抽出。抽出不能ファイルは空文字列 + `logger.warning`。P-014 を追加。テスト 309 → 302 件（dead code テスト約 26 件削除、`extract_management_number` 等 19 件追加）。
- **2026-05-21**: 増分処理（管理番号での重複検知）を追加。出力一覧シートに既存の管理番号を持つ PDF は download / Claude API 呼び出しの前にスキップし、新規 PDF のみ処理する。仕様確定の際に「強制再実行（`force_reprocess` / `--force-reprocess`）」オプションは不要と判断し、一度実装しかけた `force_reprocess` 経路（`main.py` / `batch_main.py` の引数・argparse フラグ・分岐）を完全撤去。重複検知は無条件で有効とし、再処理は出力シートの該当行を手動削除して行う運用に統一。管理番号なし PDF は重複検知不可のためスキップ（fail-loud）。P-015 を追加。
- **2026-05-21**: 添付資料ファイルのパススルー処理を追加。ファイル名に「【添付資料】」を含む PDF は実践事例の補足資料であり、AI 処理（テキスト抽出 / Claude API / コメントページ生成 / PDF 結合）を一切せず、同じ管理番号（`NNN-NN-N`）のメイン実践事例 PDF と同じ `<医院名>/<個人名>/` フォルダへ元ファイル名のままコピーする。入力をファイル名で「メイン」「添付資料」に早期分類し（`utils.is_attachment_filename`）、メイン処理ループで管理番号 → `(医院名, 個人名)` の対応表を構築、添付資料はその表を引いてコピー + 出力一覧シートに「【添付資料】<元名>」で記録。Batch モードでは添付資料を Claude API に投げず、`batch_attachments.json`（`batch_prep.json` とは別ファイル）で Step1→Step4 に引き継ぎ、Step4 でメインと同じフォルダへコピー。重複判定セットは実行開始時の 1 スナップショットで、メイン処理が同一実行内の添付資料判定に影響しないようにした。メイン不在の添付資料は警告つきスキップ。P-016 を追加。テスト 319 → 342 件（`is_attachment_filename` 8 件、通常モード 7 件、Batch モード 6 件、integration smoke 2 件）。
- **2026-05-21**: Google Sheets/Drive API に一過性エラーの自動リトライを追加。本番のフォルダ自動検出モード実行中、`sheets_client.get_processed_management_numbers` 内の `spreadsheets().get(...).execute()` が Sheets API の 503（The service is currently unavailable）でクラッシュした。RCA: Google API クライアント（`sheets_client.py` / `drive_client.py` / `discover.py`）はリトライ機構を持たず、5xx・429 が 1 回起きるとワークフロー全体が落ちる。修正: `config.py` に `GOOGLE_API_NUM_RETRIES = 5` を定義し、grep で洗い出した全 14 件の `.execute()`（sheets 9・drive 4・discover 1）と `download_pdf` の `next_chunk` 1 件に `num_retries` を付与。`googleapiclient` が 5xx/429 を指数バックオフ + ジッターで自動再試行する（4xx の恒久エラーはリトライしない正しい挙動）。P-017 を追加。テスト 342 → 350 件（リトライ引数検証 8 件追加）。
- **2026-05-21**: 医院フォルダ名に医院番号を前置 + 医院フォルダURLシートを追加。(1) 医院フォルダ名を `<医院番号>_<医院名>`（例 `001_三浦歯科医院`）に変更。医院番号は管理番号 `NNN-NN-N` の先頭セグメント（`utils.extract_clinic_number`）。管理番号の先頭セグメントが 3〜5 桁可変になったため `extract_management_number` の正規表現を `^\d{3}-\d{2}-\d` → `^\d{3,5}-\d{2}-\d` に拡張（4〜5 桁医院番号の PDF がスキップされていた）。(2) 医院ごとに 1 行、医院フォルダ URL を `<出力シート名>_医院` シート（3 列: 医院番号 / 医院名 / 医院フォルダURL）へ記録。`sheets_client` に `get_recorded_clinic_numbers` / `append_clinic_folder_record` を追加し、`_ensure_output_sheet` をヘッダー長から列数を決める汎用ヘルパー `_ensure_sheet_with_header` に一般化。重複記録防止は実行開始時のスナップショット + in-memory set。`drive_client.upload_pdf_to_clinic_person` の戻り値に `clinic_folder_id` を追加。出力一覧シート（6 列）の医院名列は AI 抽出値そのまま（医院番号なし）を維持。添付資料もメインと同じ医院番号付きフォルダへコピー。P-018 を追加。テスト 350 → 390 件（`extract_clinic_number` 11 件、`extract_management_number` 桁数拡張 2 件、sheets 22 件、drive 1 件、main 5 件、batch_main 5 件、integration smoke 3 件 ほか）。既存の番号なしフォルダは孤立する（自動移行はしない）。
- **2026-05-25**: 医院フォルダの識別を医院番号ベースに変更（名前表記揺れで重複作成しない）。PR #33 で医院フォルダ名を `<医院番号>_<医院名>` 形式にしたが、フォルダの検索・再利用にフォルダ名全体を使っており、AI が同じ医院でも医院名を違う表記で抽出すると（`三浦歯科医院` vs `三浦歯科` vs `医療法人三浦歯科`）同じ医院番号で別フォルダが量産されていた。P-009 の正規化（NFKC＋空白除去）は語そのものの違い（接尾語の有無）を吸収できない。`drive_client.find_or_create_clinic_folder` を新規追加し、医院フォルダの **識別キーを医院番号のみ**（フォルダ名の `<医院番号>_` プレフィックス前方一致）に変更。既存フォルダ再利用時は医院名部分が違っても **リネームしない**。同じ医院番号で複数フォルダが既存する場合（本修正前にできた重複）→ フォルダID昇順で決定論的に1つ選ぶ + 警告ログに重複ID一覧を出し手動統合を促す。医院番号が空（管理番号なし）の PDF は元の名前ベース照合にフォールバック。`drive_client.upload_pdf_to_clinic_person` のシグネチャを `clinic_number` + `clinic_name` の別引数に変更。main / batch_main の呼び出し側を、医院フォルダ名 pre-build (`f"{n}_{name}"`) から `clinic_number` / `clinic_name` を分離して渡すように変更。case_map (添付資料パススルー対応表) も `(医院フォルダ名, 医院名, 個人名)` から `(医院番号, 医院名, 個人名)` に変更し、添付資料アップロード時に同じ `find_or_create_clinic_folder` 経由でメインと同じ医院フォルダへ合流させる。P-019 を追加。テスト 390 → 401 件。
- **2026-05-25**: Gmail 下書きの本処理フロー組み込み。`src/gmail_client.create_draft` は実装済みだったが main / batch_main から呼ばれていなかった（README §391 で「v2 では未使用」と明記済み）。設計: スプレッドシートに新規タブ `メールアドレス一覧`（5列: 医院番号 / 医院名 / 個人名 / 個人メール / 医院メール）を追加し、`sheets_client.read_email_records` で読み込み、`lookup_email` で `(医院番号, 個人名)` 完全一致 → 個人メール優先で TO 決定、医院メールは個人メールあり時のみ CC（無いとき TO に降格）、完全一致なしのとき同じ医院番号の他の行から医院メールを 1 つ拾うフォールバック、すべて空ならスキップ + 警告。`create_draft` に `cc_email` 引数を追加。`ProfileConfig` / `RunConfig` に `email_sheet_name` を追加（YAML 省略可、既定値は `EMAIL_SHEET_NAME` = `メールアドレス一覧`）。`email_records` はメインループ開始前に 1 回だけ読み込み、メイン経路 + 添付資料経路で共有（API 呼び出しを 1 回読みで済ます）。下書きは PDF アップロード成功後・シート追記後の位置に組み込み、例外は `logger.error` でログ出して処理続行（fail-soft）。下書き重複作成防止は管理番号デデュープ（P-015）に依存し、独自リトライ・重複チェックは入れない（P-020）。テスト 401 → 436 件（gmail_client 6 件 / sheets_client 16 件 / main 6 件 / batch_main 5 件 / integration smoke 2 件）。P-020 を追加。
- **2026-05-26**: 参加者マスターシートに統合（医院名標準化 + Gmail 下書きの TO）。PR #35 で追加した「メールアドレス一覧」シート方式（5 列: 医院番号 / 医院名 / 個人名 / 個人メール / 医院メール）を廃止し、ユーザーが既に運用している「参加者マスター」シート（5 列: 管理番号 / 医院名 / 参加者名 / 申し込み会場 / メールアドレス）を **唯一の lookup ソース** に統合。理由: ユーザーが新セミナーごとに 1 シートを準備する運用に合わせて、(a) 医院名の表記統一（フォルダ名・出力シート列・PDF ヘッダーすべて同じ標準名）、(b) Gmail 下書きの TO ルックアップ、を同じシートで賄えるようにした。`sheets_client` の旧 `EmailRecord` / `read_email_records` / `lookup_email` を削除し、新 `MasterRecord` / `read_master_records` / `lookup_clinic_name` / `lookup_email_by_management_number` を追加。医院名 lookup は管理番号 prefix（`101-`）の **前方一致**、メール lookup は管理番号 **完全一致**。`gmail_client.create_draft` の `cc_email` 引数は将来再利用のため残すが、main / batch_main からは常に `None` を渡す（現運用では CC を使わない）。`ProfileConfig` / `RunConfig` の `email_sheet_name` を `master_sheet_name` に rename、`config.EMAIL_SHEET_NAME` を `MASTER_SHEET_NAME` に rename。lookup ミス時の fallback: 医院名は AI 抽出値で代用 + 警告ログ、メールは下書きスキップ + 警告ログ（fail-soft、PDF 処理は続行）。`master_records` はメイン経路 + 添付資料経路で共有（1 回読み）。`case_map` の医院名はマスター標準化済みの値を保持し、添付資料経路で再 lookup しない。テスト 436 → 440 件（sheets_client 16 件入替: EmailRecord 系 16 件削除 → MasterRecord 系 16 件追加 / main 8 件入替 / batch_main 7 件入替 / integration smoke 2 件入替）。`profiles/jissen_2024_q1.yaml` に `master_sheet_name` 指定例を追記、`README.md` §4-4 を全面書き換え。P-021 を追加。
- **2026-05-26**: Gmail 下書きが全件 TO 空になる事象を調査。原因は **コードではなく運用** だった。ログに `Sheets: 参加者マスター 0件を取得 (参加者マスター)` が大量出力されており、デフォルト `参加者マスター` タブが空（ヘッダーのみ自動作成された状態）のまま PDF 処理を実行していた。ユーザー意図はセミナーごとに **同じ「参加者マスター」タブの中身を差し替える** 運用で、`<セミナー名>_参加者マスター` のようなプレフィックス付き別タブを作る運用ではない（一時的にそういうタブを作っていたが、コードの自動連携がない以上プレフィックスは無意味と判断）。最終対応: `profiles/jissen_default.yaml` には `master_sheet_name` を **追加しない**（デフォルト `参加者マスター` を使う）。代わりに YAML コメントで「タブが空だと全件宛先空でフォールバック下書きになるので、実行前に行が入っているか確認すること」と明記。教訓: (1) 「auto-create on missing」は安全側に見えて設定漏れを **黙って吸収して空動作する** サイレント失敗を生む。`_ensure_*` 系で新規作成時に WARNING を出す改善余地あり（次回改修候補）。(2) コード変更前にユーザーの運用意図（タブ名運用 / 設定運用 / 自動連携、のどれを望むか）をまず確認すること。本件は最初に「マスター内容が空」可能性を提示すべきだった。
- **2026-05-29**: 1000-PDF 完走監査 → 重大欠陥 4 件 + 高リスク 3 件を修正（P-023）。並列 5 エージェント（batch-orchestrator / pdf-triage-officer / resource-cost-sentinel / idempotency-guardian / output-verifier）で 1000 件 Batch 完走耐性を監査し **NO_GO** verdict が出たため、以下を修正:

  **CB-1: `batch_prep.json` から `pdf_text` を捨てない**。旧仕様は「save_items から pdf_text を除外」していたため、別 GHA 実行から `--step submit` を呼ぶと Batch API に空 prompt が投げられて全件 garbage が返る本番事故が起こる構造だった。`_atomic_write_json` でアトミック保存し、Step1→Step2/Step3/Step4 を別 GHA 実行で繋げるシナリオに対応。

  **CB-2: step3 結果も `batch_results.json` に永続化 + run() で disk からの自動ロード**。submit / results / pdfs のいずれかを単独実行する場合、in-memory 状態が無くても `_load_items_from_disk` / `_load_results_from_disk` で復元される。これで 6h GHA timeout を回避するための「step 分割実行」が実装上初めて機能する。

  **CB-3: Step4 開始時に処理済み管理番号を再スナップショット**。`step4_processed = sheets_client.get_processed_management_numbers(...)` を Step4 冒頭で再取得し、各 item が既に Sheets に書かれている場合は Drive アップロード・Sheets 追記・下書き蓄積をスキップ。Step4 部分失敗からの再実行で Drive/Sheets/Gmail 重複が出ないようにした。`stats["skip_already_processed"]` を新設して可観測化。

  **H-2: Sheets API rate throttle**。`_throttle_sheets_write()` で 50 writes / 60 sec を能動的に強制（ハード上限 60/min の手前）。`append_output_record` / `append_clinic_folder_record` の直前で呼ぶ。1000 PDF 規模の Step4 で 429 quota_exceeded が連発して落ちる事故を予防。`GOOGLE_API_NUM_RETRIES=5` は一過性エラー対策であり、quota の自衛策ではない（P-017 補強）。

  **H-5: ログローテーション**。`logs/jissen_comment.log` が GB 級まで肥大化して artifact upload / Codespaces disk を食い潰す事故が観測されていた。`logging.handlers.RotatingFileHandler(maxBytes=100MB, backupCount=5)` に切り替え。`setup_logging()` の多重初期化防止（既存ハンドラ検知で early return）も同時に対応。

  **M-1: Drive 同名ファイル重複アップロード防止**。`drive_client.upload_pdf` でフォルダ内の同名ファイルを `_find_file_in_folder` で先に検索し、既存があれば再アップロードせず既存 ID/URL を返す。同名複数（過去の重複の名残）は ID 昇順の先頭を採用 + WARNING。Drive は同名・同所のファイル重複を許容するため、Step4 再実行で同じ PDF が複数アップロードされる構造的バグへの対処。

  **M-2: Step1 スキップ manifest の可視化**。`batch_step1_skips.json` を新設して、管理番号なし / 処理済み / 抽出失敗 / 取得エラーの 4 分類で失敗 PDF を file_name + 理由 + （あれば）エラーメッセージ込みで永続化。Step1 のサマリーログにも 4 分類のカウントを出す。1000 件中の silent skip が後追いできる。

  **GH-1: GitHub Actions concurrency**。`generate_comments.yml` に `concurrency.group` を追加し、同じ profile / target_folder への同時 2 実行を直列化（`cancel-in-progress: false` でキューに入る）。並行実行による Drive/Sheets/Gmail での同一 PDF 重複処理を防ぐ。

  テスト 477 → 507 件（22 件 P-022 用 + 8 件 P-023 用）。新規テスト内訳: Sheets throttle 3 / Drive 重複防止 2 / batch state 永続化 3。

  教訓: (1) **「副作用としてのリソース生成」は別 step 実行で破綻する**。Step1 が pdf_text を捨てたのは「ファイルサイズ削減」の善意だったが、step 分割の前提を破った。永続化は機能と粒度のセットで設計する。(2) **GHA 6h vs Batch 24h の不整合は構造的**。step 分割を実装上 functional にするのは前提条件。(3) **rate limit は retry でカバーできない領域がある**。GOOGLE_API_NUM_RETRIES は一過性エラー対策で、quota 自衛にはアクティブ throttle が要る。(4) **重複防止は per-resource で設計する**。Drive ファイル単位、Sheets 行単位、Gmail 下書き単位それぞれにベキ等キーが要る。今回は Drive と Sheets を Step4 冒頭の `processed` 再スナップショット + 同名検索でカバー、Gmail は管理番号デデュープに依存（既存設計を継承、改善余地あり）。
- **2026-05-26**: 包括的 QA キャンペーン → NO_GO 解消（P-022）。並列 3 エージェント（qa-orchestrator / profile-system-architect / integration-validator）で直近 PR #36/#37/#38 の master-sheet 統合を監査し、Critical 3 件 + High 2 件 + Medium 1 件を発見・修正。修正内容: **(F-01) 短い個人名のファジー一致を無効化**: 正規化後 1-2 文字 CJK 名は Levenshtein 距離 1 で他人を巻き込みやすい（`木` ↔ `林` ↔ `森`）。`lookup_email_by_clinic_and_person` で `len(normalized_target) < 3` のときは完全一致のみ採用し、ファジーは WARNING でスキップ。**(F-05/F-11) サイレント auto-create の解消**: `_ensure_sheet_with_header` を `bool` 戻り値（新規作成したか）に変更し、`_ensure_master_sheet` が新規作成時に WARNING を出す（スプレッドシート ID 込み）。`read_master_records` も 0 件取得時は INFO → WARNING に格上げ。出力一覧シートと医院シートは新規作成が正常運用なので INFO のまま。**(F-09) discover モードのセミナー間誤送信防止**: `RunConfig.from_discovered` で `master_sheet_name = f"{target_folder_name}_参加者マスター"` を派生。全セミナーが既定タブを共有して別セミナーの参加者に誤送信するリスクを除去。**(F-02) 医院番号ゼロパディング桁数違いの吸収**: `_normalize_clinic_number` を追加し `"001"` ↔ `"00001"` を同一医院として扱う。`lookup_clinic_name` と `lookup_email_by_clinic_and_person` の両方で使用。**(F-10) Q2/Q3/Q4 YAML コメント追加**: 既定タブ共有による意図しない参加者リスト共有を運用者に明示。**(F-06) 同一メール複数人下書き**: 共有メール（家族・医院）に異なる個人名が紐づくとき、件名・本文に `"先頭名 ほかN名"` を入れて受信者の混乱を防ぐ。**(pdf_paths 型一貫性)**: メール空経路の `gmail_client.create_draft(pdf_paths=...)` を単一 `Path` から `list[Path]` ラップに統一。テスト 477 → 499 件（22 件追加: 短名ファジーガード 4 / 桁数正規化 3 / 新規作成 WARNING 4 / 0 件 WARNING 2 / discover 派生 2 / グループ化下書き main 4 / batch 3）。P-022 を追加。教訓: (1) **読み取り API が副作用としてリソースを生成すべきではない**。少なくとも生成した瞬間は明示的に WARNING で運用者に伝えること。(2) **CJK 短名のファジー一致は誤マッチ率が高い**。距離ベースの match は文字列長で閾値を変えるか、短い名前では無効化する。(3) **「全セミナー共通の既定値」は誤送信の温床**。セミナー固有のリソース（マスターシート、出力フォルダ、メンバーリスト）は **必ずセミナー名 prefix で物理分離** すること。
- **2026-05-29**: 医院フォルダ名を参加者マスターの確定医院名へ同期（既存フォルダもリネーム、P-019 の限定的緩和）。要望は「PDF（ファイル名先頭）の医院番号 → 参加者マスター照合 → 医院名をフォルダ名に反映」。新規フォルダは P-021 で既にマスター医院名を最優先使用済みだったが、**同じ医院番号の既存フォルダは P-019 の「リネームしない」仕様で再利用時に旧名のまま**残り、マスター登録前に AI 抽出名で作られたフォルダにマスター医院名が反映されなかった（＝真の gap）。対応: `find_or_create_clinic_folder` / `upload_pdf_to_clinic_person` に `clinic_name_authoritative: bool = False` を追加。**マスター由来の確定名のときだけ**（`bool(clinic_name_from_master)`）、既存フォルダ名が確定名と異なれば `files().update` でリネーム。AI 抽出値（`authoritative=False`）ではリネームしない＝`三浦歯科` ↔ `三浦歯科医院` の往復 churn を防ぐ P-019 の意図は維持。リネームはフォルダ ID・URL 不変なので医院フォルダ URL シートの既存リンクは保持。リネーム失敗は WARNING のみで続行（フォルダ ID で処理継続、1000 件中 1 件の失敗で全体を止めない）。呼び出し 3 経路（main / batch_main 本体 / batch_main 添付資料）で確定判定を渡す（添付資料は `master_records` から再判定）。テスト 507 → 511 件（rename 実行 / 一致時無動作 / 非確定時非リネーム / 失敗非致命 の 4 件）。教訓: (1) **要望された機能が「ほぼ既存」のとき、本当の差分は意図的な設計判断の中にある**。今回の真の gap は P-019 の「リネームしない」で、新規命名ロジックではなかった。コードを読み「どこまで出来ていて何が足りないか」を特定してから実装方針を確認した。(2) **音声入力由来の用語ゆれ（委員 vs 医院）と無関係な末尾句（準備中）は実装前に必ず確認する**。コードベースの実語彙（医院 / 参加者）に照らして 3 点確認し、「委員＝医院の言い間違い」「準備中は無視」と判明、誤実装を回避。(3) **意図的な抑制（P-019 のリネーム停止）を緩和するときは元の意図を壊さない条件を足す**。"authoritative なソース由来のときだけ" という条件で churn 防止（元の目的）と反映（新要望）を両立。
- **2026-05-29**: 自動検出モードの参加者マスター参照先を共有「参加者マスター」へ変更（F-09 を撤回）。ユーザー報告「フォルダ名の医院名がスプレッドシートの医院名と一致しない」の根本原因。自動検出モード（`--target-folder テストN`）は F-09（P-022）で `master_sheet_name = f"{target_folder_name}_参加者マスター"`（例 `テスト9_参加者マスター`）を読んでいたが、ユーザーは実データを共有の `参加者マスター` タブに入力していた。システムは空の per-folder タブ（`read_master_records` がヘッダーのみで自動作成）を読み → `lookup_clinic_name` が "" を返し → 医院名が AI 抽出値にフォールバック → フォルダ名がマスター医院名と不一致、かつ Gmail 下書きも宛先空、という事故が起きていた。対応: `discover.RunConfig.from_discovered` の `master_sheet_name` を `MASTER_SHEET_NAME`（共有 `参加者マスター`）に変更。これでプロファイルモード・自動検出モードの両方が同じ共有タブを読む。トレードオフ: F-09 が防いでいた「全セミナー共有タブによるセミナー取り違え」リスクは運用規律に委ねる（実行前に `参加者マスター` の中身を対象セミナーのデータへ差し替える＝ユーザーの既存運用、2026-05-26 エントリと整合）。下書きは自動送信されない（レビュー前提）ため、誤タブのままでも送信事故には直結しない。test_discover の F-09 回帰テスト 2 件を「共有タブを読む」検証に置換（511 件維持）。README の医院フォルダ命名記述も PR #41 のリネーム挙動に合わせて正確化。教訓: (1) **「安全のための分離」と「ユーザーの実運用」が食い違うと、分離はサイレントな空読みを生む**。F-09 は誤送信を防ぐ意図だったが、ユーザーが共有タブ運用だったため逆に「マスター未参照」を量産した。安全機構は実運用フローに沿わせる（沿わせられないなら空タブ実行時に明示警告/HARD FAIL で気づかせる — `read_master_records` の 0 件 WARNING は既にあるが運用者の目に入っていなかった）。(2) **同一論点で過去に相反する判断（2026-05-26 の単一タブ運用 vs F-09 の per-folder 分離）が残っていると事故になる**。最新のユーザー意図を確認して一方に寄せ、矛盾を残さない。
- **2026-05-29**: CI「Python テスト」の transient 失敗を root-cause 修正（フォント DL リトライ）。PR #42 で CI のみ失敗（ローカル / clean worktree / 最新依存 venv の全てで 511 passed のため再現せず）。原因: `test_pdf_creator` / `test_pdf_merger` が実 `ensure_fonts()` を呼び、`assets/*.ttf`（.gitignore で fresh checkout に不在）を GitHub raw から都度ダウンロードしていた。リトライ無しのため一時的ネットワーク障害（5xx / タイムアウト）で即 `RuntimeError` → テスト失敗。ローカルはフォントがキャッシュ済みで早期 return するため再現しない（＝CI 限定 flaky の典型）。修正: `ensure_fonts()` を指数バックオフ（2/4/8 秒）最大 4 回リトライ化（P-017 と同思想、本番 1000 件実行の CDN 一時障害耐性も向上）。未使用の `fonts` dict / `base_url` を削除。pytest 511 → 514 件。教訓: (1) **テストが実ネットワーク I/O に依存すると CI 限定 flaky になる**。ローカルはキャッシュ / 既存ファイルで隠れて気づけない。CI-only 失敗は「fresh checkout で初めて走る I/O（DL・ファイル生成）」をまず疑う。(2) **切り分けは CI 環境に寄せる**（clean worktree + 最新依存 venv）。それでも再現しなければ「外部依存 × 実行タイミング」を疑う。(3) **外部取得は最初からリトライ前提で書く**（quota 用 throttle とは別に、一過性エラー用のバックオフ retry）。
- **2026-06-02**: 本番ラン途中のクレジット切れに fail-fast 停止を導入（reproduce-first、P-024）。本番 GHA ラン 164 件中 49 件が同一エラー `BadRequestError: credit balance is too low` で失敗（88 件成功 → 残高ゼロ → 残り全件失敗）。真因は請求側（残高切れ）で、本 PR はそれを早期検知して停止する**堅牢化**（49 件の実消去にはクレジット追加が必要）。RCA: `main.run` / `batch_main` が per-PDF 例外を一律 `except Exception: continue` で握りつぶし、「以降のどの API 呼び出しも必ず失敗する恒久条件」と「1 件固有の失敗」を区別していなかったため、残高切れ後も 49 回無駄に API を叩きエラーログを乱立させた。reproduce-first で先に失敗テスト（残高切れ 400 / 認証エラーをモックし「ランが即停止し残り PDF を処理しない／無駄に API を叩かない」を検証）を書いて red を確認 → 実装で green。修正: `comment_generator` に `PermanentRunFailureError` + `is_permanent_run_failure`（型 = AuthenticationError/PermissionDeniedError、汎用 400 は message の billing 文言で判定）+ `permanent_failure_message` を追加。`generate_comment_with_metadata` は恒久エラーをリトライせず即 `PermanentRunFailureError` へ変換送出（一過性リトライ tuple と分離）、request-specific 400（プロンプト過大等）は従来通り即 raise（per-PDF fail-soft）。`main.run` は `except PermanentRunFailureError` で break → 添付資料パススルーもスキップ → 成功済みの下書き flush + 一時ファイル削除 → 「中止」マーカー追記 → 例外再送出で GHA 非ゼロ終了。Batch は `submit_batch`/`get_batch_status`/`get_batch_results` の 3 Anthropic 呼び出しで変換し、`step2`/`step3` 経由で `run` 外へ自然伝播（握りつぶす except なしを確認）。横展開 grep: Anthropic 呼び出しは `comment_generator` の 4 箇所のみで全て対処済み、永続エラーを握りつぶして無駄継続する箇所は他に無し。落とし穴: `except comment_generator.PermanentRunFailureError`（モジュール経由参照）は `comment_generator` 全体をモックする既存テストで `except <MagicMock>` → `TypeError` を誘発し integration smoke 3 件を巻き込んだため、例外クラスを `main.py` へ直接 import して解消。pytest 568 → 583 件（+15: classifier 8 / 即送出 3 / main halt 2 / batch halt 2）、mypy Success 維持。reporter: 本番ログ全件解析（ユーザー報告）。

- **2026-06-02**: Batch 回収パス（`--step results --batch-id`）が出力 0 件で終わる no-op を根本修正（P-026）。本番で Batch 投入後、別 GHA ランで `--step results --batch-id <id>` を実行しても PDF/Drive/シートが一切生成されなかった。RCA は 3 層: (1) `run()` の step4 が `step in ("all","pdfs")` ゲートにあり `results` から呼ばれない（結果取得して即終了。README は `--step results` を回収コマンドと記載していたが no-op）。(2) 仮に step4 に入っても items を `batch_prep.json` から読むが、別ジョブで死んだ回収ランには同ファイルが無い（`logs/` は gitignore・artifact も復元されない）→ 空ループで「成功 0 件」の無言失敗。(3) `custom_id` が位置依存（`item_0001`…、シート dedup 後の Drive 走査順で連番付与）で、Drive を再走査しても並び・dedup がずれて Anthropic 結果（`batch_results.json` の key）と突合できない＝「ただ再走査」では不十分。修正: (D1) `custom_id` を Drive file id 由来の安定 ID（`_custom_id_for_file`、Anthropic 制約 `^[A-Za-z0-9_-]{1,64}$` を超える/異文字は SHA-256 fallback）にし step1 で付与 → 再走査で同一 ID を再現でき結果と確実に突合。(D2) `reconstruct_items_from_drive` 新設（`list_pdfs` + ファイル名分類のみ、本文 DL/抽出なしの軽量再構築。添付資料 `batch_attachments.json` も再構築）。(D3) `_resolve_items_for_step4`（`batch_prep.json` 優先＝旧 positional バッチも復元、無ければ Drive 再走査）。(D4) ルーティングは `is_recovery = step=="results" and batch_id is not None`（`batch_id.txt` 補完前に確定）で「明示 batch_id の results のみ step4 完走」。discrete `results`（batch-orchestrator の分割運用）は従来通り結果取得のみ＝長時間ポーリング直後の PDF 生成で GHA 6h 超過を防ぐ。(D5) `results` 非空 & items 空は `RuntimeError` で loud 停止（無言 0 件撲滅）。横展開: `custom_id` は `comment_generator.create_batch_requests` が pass-through なので step1 の付与変更だけで全段に波及。E2E smoke 6 件が旧 positional key をハードコードしていたため file id 由来 key へ更新。pytest 646 → 652 件（+12: custom_id 安定性 2 / Drive 再構築 2 / items 解決 3 / loud guard 1 / 回収 E2E 2 / discrete 非実行 1、＋ smoke 6 件修正）、mypy は既存の yaml/requests stub 警告のみ（無関係）。教訓: (1) **「ステップ分割で再開可能」を謳う設計は、各 step が前段の永続物に依存する箇所を列挙し、永続物が無い経路（＝本当の障害時）を実際に通せるか検証する**。今回 step4 は `batch_prep.json` 前提で、それが無い「真の回収シナリオ」が未検証だった。(2) **再構築のキーは位置でなく内容で**。連番 custom_id は「同じ入力集合・同じ順序」を暗黙の前提にしており再走査・dedup 変動で壊れる。冪等な突合には content-addressed ID を使う。(3) **無言の 0 件成功は最悪の失敗**。回収が空振りしても完了マーカーは「成功 0 件」を書くため、loud fail を入れて運用者が気づけるようにする。reporter: ユーザー（本番 67 件の回収不能報告）。

- **2026-07-14**: チーム配布メンバーも出力一覧シートに記録（P-035）。Phase 24 本番投入後、ユーザーから「出力フォルダにはチーム全員のフォルダが生成されたが、出力一覧シートには提出者しかリスト化されない」と報告。Phase 24 実装時にユーザー自身が「出力一覧シートは報告者 1 行のみでよい」と明示的に確認・回答していたが、実データを見て初めて「配布先が一覧できないと不便」と気づいた形。対応: `run_common.distribute_team_copies` の戻り値を配布件数（`int`)から各メンバーの `{"clinic_name", "person_name", "drive_url"}` 辞書のリストに変更し、メンバー自身のアップロード結果（`webViewLink`）を呼び出し側に渡せるようにした。main.py / batch_main.py は配布成功後（P-031 の「配布 → 記録」順序は維持）、戻り値を使ってメンバーごとに `append_output_record` を追加で呼ぶ。メンバー行は報告者と**同じ管理番号**を使い、実践事例名を `【チーム配布】<実践事例名>` にして報告者本人の行と区別する（`passthrough_attachment` の `【添付資料】<元名>` マーカーと同じ「親と同じキーを共有しつつ別行として記録する」パターンを踏襲）。`get_processed_management_numbers` の重複判定（A 列の値の有無のみ見る）はメンバー行が増えても影響を受けない。既存 e2e テスト（`test_team_file_distributed_to_all_members_before_sheet_record` / `test_distribution_happens_before_sheet_record` / batch 側の対応テスト）を新しい `append_output_record` 呼び出し回数（3 回 = 報告者 1 + メンバー 2）に更新。pytest 767 件維持（既存テストの契約更新のみ、新規追加なし）、mypy clean。README §4-5 を更新。教訓は P-035 参照。reporter: ユーザー（本番運用後のフィードバック）。

- **2026-07-14**: CDC 医院見学レポート（`XXX-YY` 2 セグメント）が出力されない事象を修正。ユーザー報告「CDC の医院見学レポートは通常の `XXX-YY-Z` ではなく `XXX-YY` の表記で、現在出力されない」。根本原因は `utils._MANAGEMENT_NUMBER_PATTERN` が `^(\d{3,5})-\d{2}-\d`（3 セグメント固定）で、2 セグメントのファイル名では `extract_management_number` が空文字列 → `select_new_targets` で「管理番号なしスキップ」されていたこと。修正: パターンの 3 番目セグメントを任意化 `^(\d{3,5})-\d{2}(?:-\d)?`。`(?:-\d)?` は**貪欲（既定）**なので `001-01-0` は従来どおり `001-01-0` を返し（2 セグメントで止めない）、既存の 3 セグメント抽出は完全に不変。`001-01医院見学.pdf` は `001-01` を返す。CDC レポートは専用マーカー（`チーム実践_`/`【添付資料】`）を持たず純粋に管理番号の形だけで判別されるが、2 セグメント管理番号はマスターの `NNN-NN`（個人単位）と**完全一致**するため `lookup_participant_by_management_number` / `lookup_email_by_clinic_and_person` / `lookup_clinic_name` はいずれも無改修で機能する。重複判定（`get_processed_management_numbers`、A 列の値の有無のみ）も無改修。警告文言「NNN-NN-N 形式でない」→「NNN-NN-N / NNN-NN 形式でない」に更新（main/batch_main/run_common 計 4 箇所）。既存 test_utils の 18 ケース（3 セグメント・桁数境界・全角・非文字列など）を新パターンで**全て手検算してから**実装し、退行ゼロを確認。pytest 767 → 773 件（+6: CDC mgmt 5 / clinic 1、うち 1 件は 3 セグメント非退行の回帰）、mypy clean。教訓: (1) **正規表現で「末尾セグメントを任意化」するときは貪欲/非貪欲がデフォルト挙動を左右する**。非貪欲 `(?:-\d)??` にすると既存の 3 セグメントが 2 セグメントに切り詰められて全件退行する。任意化は「既存の最長一致を保つ = 貪欲」であることを既存テストの手検算で必ず固定する。(2) **フォーマット差だけで種別が決まる文書は、判別ロジックを 1 箇所（管理番号抽出）に集約すると波及が最小になる**。CDC レポートはマーカー不要で、抽出パターンを広げるだけで lookup/dedup/フォルダ振り分けが全て無改修で成立した（管理番号がマスターの個人単位キーと一致する設計のおかげ）。reporter: ユーザー（本番運用でのフィードバック）。

- **2026-08-25**: チーム配布メンバーの医院フォルダ URL がどのシートにも記録されない欠落を修正（Phase 27）。ユーザー報告（経営塾ベーシックのチーム宿題）は Phase 25 の再報告に見える文面（「スプレッドシートには提出者しかリスト化されない」「フォルダは作成されているが URL がリストに反映されない」）だったが、**GHA 実行ログの一次調査で切り分けた**: run #116(7/31)/#117(8/5)/#118(8/25) いずれも出力一覧シートへ【チーム配布】メンバー行 52 件が正常追記されており（Phase 25 は機能している）、一方 `_医院` シート（医院フォルダURL一覧）への追加は 8 件 = 提出者の医院のみ。配布で「Drive: 医院フォルダ新規作成」が約 25 医院分走っているのに、その URL の記録経路が存在しなかった。根本原因: `ClinicFolderRecorder.record` の呼び出しが報告者経路にしかなく、`distribute_team_copies` は メンバーの `clinic_folder_id` を返していなかった。修正: 戻り値メンバー辞書に `clinic_number` / `clinic_folder_id` を追加し、main/batch のメンバーループで `clinic_recorder.record` を呼ぶ（既存の医院番号デデュープで 1 医院 1 行を維持）。教訓: (1) **「前に直したはずの症状」の再報告は、同じ機能の別シート/別出力面の欠落を疑う**。ユーザーは「リスト」という言葉で出力一覧と _医院 シートを区別しない。修正済み機能の再報告を「動いていない」と決めつけず、本番ログで「どの出力面に何行書かれたか」を数えてから直す。(2) **新しい出力先（フォルダ等）を作る機能を追加したら、その URL/ID を記録する既存シートへの反映も同じフェーズで棚卸しする**。Phase 24 で医院フォルダを新規作成する経路を足したとき、_医院 シートへの記録は報告者経路にしか無いことを見落とした。副次修正: anthropic SDK を `>=0.40.0,<1.0` に上限ピン。1.0.0 は `messages.create()` から `temperature` 引数を削除（httpx2 移行を伴うメジャー）しており、通常モード（src.main）の同期呼び出しが TypeError で即死し得た + mypy が typeddict-unknown-key で落ちる。requirements が `>=` のみだと**本番は成功していても（Batch 経路は TypedDict が実行時検証しないため無事）休眠経路が静かに壊れる**。メジャーバージョン境界は上限ピンで守り、移行は専用フェーズで行う。教訓: (3) **可変ピン（>= のみ）の依存は、fresh install する CI/本番でメジャーが出た日に突然壊れる**。休眠コードパス（今回は非バッチ同期呼び出し）は本番成功ログでは検出できないため、SDK メジャーは即日ピンして専用フェーズで移行する。reporter: ユーザー（本番運用フィードバック）+ ログ一次調査。

- **2026-08-25 (2)**: Phase 27 の PR 報告直後、ユーザーから認識合わせの指摘（スプレッドシートのスクリーンショット付き）を受け、真の要望が「シートへの URL 記録」ではなく「**出力フォルダを医院軸に加えてチーム軸（`チーム別/<所属チーム>/`）でも振り分ける**」ことだと判明 → Phase 28 として実装。仕様の分岐点（対象範囲 / フォルダ内構成 / 設置場所 / URL 一覧シートの要否）は AskUserQuestion で 4 点確定してから着手した（チーム宿題のみ / PDF 直置き / 「チーム別」親フォルダ配下 / `_チーム` タブあり）。実装: `distribute_to_team_folder`（報告者の F 列でチーム解決 → `チーム別/<チーム名>/` find_or_create → `upload_pdf` 同名スキップ冪等、失敗 raise = P-031、未登録/チーム空は None で警告は直前の `distribute_team_copies` に委譲）+ `TeamFolderRecorder`（`_チーム` タブへ 1 チーム 1 行、キーは `normalize_name_for_match` で揺れ吸収）+ sheets_client の 2 列シート 3 部品（既存の `_医院` 実装をミラー）。pytest 778 → 794 / mypy clean。教訓: (1) **ユーザーの「リスト/フォルダ」系の要望は、出力面（シートか Drive か・どの軸か）の認識合わせを最初にやる**。Phase 25（出力一覧）→ Phase 27（_医院 シート）→ Phase 28（チーム軸フォルダ）と、同じ「チーム全員分が見えない」という不満の解釈が 3 回変わった。スクリーンショットや実データを見せてもらう + 選択肢を提示して確定させるのが最短だった。(2) **新しい出力軸を足すときは、既存軸のパターン（find_or_create → upload 冪等 → Recorder でシート記録 → デデュープ）をそのままミラーする**と、テストもドキュメントも既存の型に沿って最小差分で書ける。reporter: ユーザー（スクリーンショット + AskUserQuestion 回答）。

- **2026-12-22**: 本番ログ起点のエラーゼロ化リファクタリング（Phase 29）。ユーザー依頼「このシステムにエラーが出ないようにリファクタリングしてください」。最初に本番 GHA の実行ログ 27 本（8/26〜11/17）を全件調べ、エラーと「エラーにならずに壊れていたもの」を原因別に分類してから設計した（8 問題ごとに設計担当エージェントが根本原因の確認と試作まで行い、計画を承認してもらってから実装）。WP1 Actions の Node 24 化と constraints.txt による依存固定（P-041）、WP2 入力・設定ミスの書き込み前検出と実行画面への理由表示（P-036 / P-037）、WP3 管理番号の全桁化・G 列「元ファイル名」・添付 X-k → X-0 の振り分けと「添付保留」（P-038 / P-042）、WP4 Sheets 再試行の一元化（書き込み 15 分、P-039）、WP5 引用符の無害化・出力ゲート・Batch 失敗分の同期再生成・画像 PDF の document 送信（P-040）、WP6 Gmail OFF 時の照合停止・報告者のマスター解決・pdfminer 警告抑制（P-043）、追加で `チームMTG _` の表記揺れ判定（P-044）。WP7 で実装に関わっていない 2 エージェントによる差分の敵対的レビューを行い、指摘ごとの再現テストで重大 3 件（回収での添付資料の二重記録、Batch の Step4 が Google 認証切れを握りつぶして緑で終わりバッチを回収完了にする既存の不具合 = 次回の全件再投入・二重課金の経路、修正前の形式の行の判定に添付資料・マーカー行が混ざり未処理のメインを永久スキップし得る）を含む指摘を修正（28e93cc / a77974e / ba37bb9。回帰テストが修正前のコードで失敗することを確認。WP2 で結果待ちが 404 を待たずに送出するようにした結果、未回収バッチの回収で投入からの日数に関係なく期限切れにして投入し直す経路が生まれていたため、保持期間内なら止めるようにした）。見送った指摘（同時実行の制御が入力の文字列ごと・再試行の時間枠がランの期限を知らない・版をまたぐ回収でのチーム事例の添付の出力先）は tasks/todo.md に理由つきで記録。pytest 794 → 1051 件、mypy clean。教訓: (1) **「エラーが出ない」ことを目標にするときも、まず本番ログで「エラーにならずに壊れているもの」を数える**。管理番号の切り詰め（28%）、引用符で壊れたコメントの出荷、チーム配布の漏れは、どれもエラーも警告も出ていなかった。(2) **fail-fast の規則は全モード・全ループで監査する**。通常モードだけ止めていた Google 認証切れが、Batch では二重課金の経路になっていた（P-046）。(3) **回収・再実行の経路を足したら、再生する副作用ごとに永続側の記録で冪等か確かめる**（P-045）。(4) **独立レビューには「指摘ごとに再現テストを書く」ことを求める**と、推測の指摘が残らず、修正の確認（修正前のコードで失敗すること）にもそのまま使える。reporter: ユーザー（依頼）+ 本番ログ一次調査 + 独立レビュー。
