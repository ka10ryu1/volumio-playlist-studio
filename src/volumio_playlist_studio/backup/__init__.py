"""PC の引っ越し・復旧用に、利用者のデータを ZIP にバックアップし、別の PC で復元する。

Windows では `backup.cmd` / `restore.cmd` → `scripts/windows/*.ps1` → `python -m volumio_playlist_studio.backup`
の順に呼び出す。ソースコードと依存関係は GitHub と uv.lock から再現するため、ZIP には含めない。

- `common.py`: 対象のアプリの設定の解決、相互排他のロック、Git の状態、ファイル操作の補助
- `archive.py`: ZIP の形式（manifest と許可するエントリ）と、ZIP の作成・検査・取り出し
- `env_file.py`: 復元時の .env の取り込み・退避
- `create.py` / `restore.py`: バックアップ・復元の処理
- `cli.py`: コマンドライン（確認の対話と終了コード）
"""
