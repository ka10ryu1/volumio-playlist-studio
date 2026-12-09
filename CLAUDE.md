# CLAUDE.md

このリポジトリの開発規約は [AGENTS.md](AGENTS.md) にまとめています。作業前に必ず読み、規約に従ってください。

@AGENTS.md

## コードスタイル（AGENTS.md への追加）

- インデントが戻る場所（if / for / while / with / try / match などのブロックの終了後）には空行を入れる。ネストの深さは問わず、ループの中やガード節（早期の return / continue / raise）の後にも入れる。ただし else / elif / except / finally / case など、同じ構文の続きを表すキーワードの前には入れない
  - `uv run python tools/insert_block_blank_lines.py src tests tools` で機械的に挿入できる（`--check` で確認のみ）
  - `tests/test_block_spacing.py` がリポジトリ全体を検査するため、守られていないと `uv run pytest` が失敗する
  - `ruff format` の後に実行する（ruff format はこの空行を削除しない）

## このプロジェクト固有の注意点

### 構成

- `src/volumio_playlist_studio/` 直下に解析・分類・選曲などのロジック、`storage/` に SQLite の読み書き、`gui/` に Streamlit の画面を置く。責務の分け方は [docs/architecture.md](docs/architecture.md) を参照
- 画面から呼ぶ一連の処理は `workflows.py` にまとめ、GUI に依存させない（バックグラウンドスレッドから実行し、テストもしやすくするため）
- 画面のモジュールは `gui/views/` に置く。`gui/pages/` という名前にすると、Streamlit が旧方式のマルチページとして扱い `st.navigation` と衝突する

### バージョンの更新

`config.py` の次の定数は、出力が変わる変更をしたら必ず更新する。評価データがどの結果に対するものかを追跡するために DB に記録している。

- `ANALYSIS_VERSION`: 音響特徴量の抽出方法を変えたとき（更新すると全曲が再解析の対象になる）
- `RULE_VERSION`: ルールベース分類の計算を変えたとき
- `JEV_QUESTION_VERSION`: Jev の質問文・候補・特徴量の区分を変えたとき
- `JEV_MOOD_QUESTION_VERSION`: 自由記述の雰囲気（`custom_mood.py`）の質問文を変えたとき。属性の基準（`classify/jev.py` の `ATTRIBUTE_QUESTIONS`）は共有しているため、基準を変えたときは両方を更新する
- `JEV_ALBUM_QUESTION_VERSION`: 子供向けのアルバムの判定（`classify/children.py`）の質問文・送る項目を変えたとき（更新すると全アルバムが再判定の対象になる）
- `TAG_READ_VERSION`: タグの読み取り方法（読む項目や解釈）を変えたとき（更新すると次のスキャンで全曲のタグを読み直す。音響解析はやり直さない）

### リリースノート

- 利用者から見える変更（新機能、画面の変更、利用者に影響する不具合の修正）を含む PR では、[docs/release-notes.md](docs/release-notes.md) の先頭（最初の項目の前）に項目を追加する。アプリの「リリースノート」画面に表示される
- 項目は `## <マージ日（YYYY-MM-DD）> #<PR 番号> <見出し>` の行で始め、詳しい説明を利用者向けの日本語で書く。PR 番号は PR を作ってから、日付はマージする日に合わせる。曲名・アーティスト名など利用者固有のデータは書かない
- 開発用のツール・テスト・CI だけの変更では追加しない
- 書式が崩れると画面にエラーが表示され、`tests/test_release_notes.py` も失敗する

### 外部サービス

- Volumio 実機とは、読み取りを REST API（`volumio_rest.py`）、プレイリストの作成・曲の追加を WebSocket（Socket.io）API（`volumio_socketio.py`）で行う。Socket.io は socket.io 2.x（Volumio 3）と 3.x 以降の両方に対応させている（[docs/volumio.md](docs/volumio.md)）。Volumio の状態を変更する通信は、ユーザーの承認なしに追加しない
- Jev は公式 SDK（`typesafe-sdk`）を使う。テストでは `httpx2.MockTransport` で HTTP 層だけを差し替え、実 API とは通信しない
- 実 API を使った検証は料金が発生するため、ユーザーの指示なしに実行しない

### 動作環境と起動

- 開発は WSL、実際の利用は Windows に直接クローンして `setup.cmd` → `start.cmd`（ダブルクリック）で起動する想定。Windows 固有の処理（パス、ランチャー）を変えるときは両方の環境を意識する
- `.env` とデータの保存先はプロジェクト直下を基準にする（`config.PROJECT_ROOT`）。ダブルクリック起動ではカレントフォルダに依存できないため
- 起動処理は `launcher.py` にまとめ、`scripts/windows/*.ps1` からはそれを呼ぶだけにする。`.ps1` は Windows PowerShell 5.1 で日本語を読めるよう BOM 付き UTF-8・CRLF で保存する
- CI の `windows-setup-and-start` ジョブが、`tests/windows/test_setup_and_start.ps1`（セットアップ → 起動 → ヘルスチェック → 停止）を Windows PowerShell 5.1 で実行する。Windows 用のスクリプトや起動処理を変えたら、手元の Windows でもこのスクリプトを実行して確認する

```bash
uv run python -m volumio_playlist_studio.launcher   # WSL・Linux
```

- LAN モード（`VPS_LAN=1`）では、localhost と判定できない接続に PIN を求める（`gui/lan.py`）。PIN 画面より前に、ライブラリの内容を表示する処理を置かない

GUI のテストは `streamlit.testing.v1.AppTest` で行う。画面単位のテストは `tests/test_gui_<画面>.py` に置き、`view_script` で 1 画面だけを表示して操作する。アプリ全体や複数の画面にまたがるテストと、画面を操作するヘルパー（`run_view`、`click` など）は `tests/test_gui.py` に置き、画面ごとのファイルから import する。

画面遷移での入力保持は、本体の `app.py` を `AppTest.from_file` で起動して検証する。関数で定義したページへの切り替えは AppTest の公開 API では扱えないため、`tests/test_gui.py` の `navigate` で登録済みページへの遷移を要求する。テスト専用の画面構成で本体の入力保持処理を代行しない。
