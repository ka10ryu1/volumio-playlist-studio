"""利用者のデータ（DB と、指定した場合は .env・マイグレーション前のバックアップ）を日付付きの ZIP にまとめる。

ZIP はまず一時フォルダに作って検証し、保存先には別名でコピーして内容を確かめてから正式な名前にする。
途中で失敗・中断しても、完成品の名前の ZIP は残らない。
"""

import logging
import os
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from volumio_playlist_studio.backup.archive import (
    DATABASE_ENTRY,
    DB_BACKUP_ENTRIES,
    ENV_ENTRY,
    ArchiveLimits,
    Manifest,
    describe_file,
    extract_files,
    read_manifest,
    write_archive,
)
from volumio_playlist_studio.backup.common import (
    AppEnvironment,
    BackupError,
    GitState,
    check_integrity,
    copy_durably,
    ensure_free_space,
    exclusive_lock,
    say,
    sha256_file,
    unique_path,
)
from volumio_playlist_studio.config import DATABASE_FILENAME
from volumio_playlist_studio.storage.database import current_version, utc_now

logger = logging.getLogger(__name__)

ZIP_NAME_PREFIX = "volumio-playlist-studio-backup-"


@dataclass(frozen=True)
class BackupOptions:
    """バックアップの指定。

    Attributes:
        output_dir: ZIP の保存先のフォルダ（ローカル、USB などの外部ストレージ、SMB/UNC の共有フォルダ）。
        include_env: .env（API キーなどの設定）を含める。
        include_db_backups: マイグレーション前の DB のバックアップ（studio.sqlite3.bak-v*）を含める。
    """

    output_dir: Path
    include_env: bool = False
    include_db_backups: bool = False


def create_backup(
    app: AppEnvironment, options: BackupOptions, *, git: GitState, app_running: Callable[[int], bool]
) -> Path:
    """バックアップの ZIP を作成する。

    Args:
        app: 対象のアプリ。
        options: バックアップの指定。
        git: アプリのフォルダの Git の状態（コミット SHA を manifest に記録する）。
        app_running: そのポートでアプリが起動しているかを返す関数。起動中なら警告して続ける。

    Returns:
        作成した ZIP のパス。

    Raises:
        BackupError: データがない、保存先に書き込めない、別のバックアップ・復元が実行中などの場合。
    """
    config = app.config()
    db_path = config.database_path
    if not db_path.is_file():
        raise BackupError(
            f"バックアップするデータ（{db_path}）がありません。"
            ".env の VPS_DATA_DIR などの保存先の設定を確認してください。"
        )

    output_dir = _check_output_dir(options.output_dir, app.project_root)
    with exclusive_lock(config.data_dir):
        if app_running(config.port):
            say(
                "注意: アプリが起動しています。この後にアプリで変更した内容は ZIP に含まれません。"
                "PC の引っ越しの直前は、アプリを終了してからバックアップしてください。"
            )

        _report_git(git)
        with tempfile.TemporaryDirectory(prefix="vps-backup-") as temp:
            work = Path(temp)
            sources = _collect_sources(app, db_path, options, work)
            schema_version = _snapshot_version(sources[DATABASE_ENTRY])
            files = tuple(describe_file(name, path) for name, path in sources.items())
            manifest = Manifest(schema_version, utc_now(), git.commit, files)
            temp_zip = work / "backup.zip"
            write_archive(temp_zip, manifest, sources)
            # 復元と同じ検査を通ることを確かめてから保存先に出力する
            limits = ArchiveLimits()
            extract_files(temp_zip, read_manifest(temp_zip, limits), None, limits)
            zip_path = _publish(temp_zip, output_dir)

    logger.info("backup created: files=%d schema_version=%d", len(files), schema_version)
    _report_created(zip_path, manifest)
    return zip_path


def _check_output_dir(output_dir: Path, project_root: Path) -> Path:
    if not output_dir.is_dir():
        raise BackupError(f"保存先のフォルダが見つかりません: {output_dir}")

    if output_dir.resolve().is_relative_to(project_root.resolve()):
        raise BackupError(
            "ZIP はアプリのフォルダの外（ドキュメント、USB メモリ、NAS の共有フォルダなど）に保存してください。"
            "アプリのフォルダに置くと、個人のデータが Git に混入するおそれがあります。"
        )

    return output_dir


def _collect_sources(app: AppEnvironment, db_path: Path, options: BackupOptions, work: Path) -> dict[str, Path]:
    data_dir = db_path.parent
    sources: dict[str, Path] = {}
    if options.include_db_backups:
        for path in sorted(data_dir.glob(f"{DATABASE_FILENAME}.bak-v*")):
            if path.name in DB_BACKUP_ENTRIES and path.is_file():
                sources[path.name] = path

    if options.include_env:
        if app.env_path.is_file():
            sources[ENV_ENTRY] = app.env_path
        else:
            say("注意: .env がないため、ZIP に含めません。")

    # DB のコピーと ZIP を一時フォルダに作るため、DB の 2 倍とその他のファイルの分を確かめる
    required = 2 * db_path.stat().st_size + 2 * sum(path.stat().st_size for path in sources.values())
    ensure_free_space(work, required, "一時フォルダ（システムのドライブ）")
    snapshot = work / DATABASE_ENTRY
    snapshot_database(db_path, snapshot)
    return {DATABASE_ENTRY: snapshot, **sources}


def snapshot_database(db_path: Path, destination: Path) -> None:
    """sqlite3 の backup API で、整合した 1 ファイルの DB を作る。

    WAL モードの DB はファイルを単純にコピーすると整合しないため、マイグレーション前のバックアップ
    （storage/database.py）と同じ backup API を使う。コピー先は WAL を使わない形式にし、整合性を検証する。

    Raises:
        BackupError: DB を読めない、または整合性の検証に失敗した場合。
    """
    try:
        # コピー元では書き込みのトランザクションを始めない（backup API が自分自身を待って止まらないように）
        with (
            closing(sqlite3.connect(db_path, autocommit=True, timeout=10.0)) as source,
            closing(sqlite3.connect(destination, autocommit=True)) as target,
        ):
            source.backup(target)
            target.execute("PRAGMA journal_mode = DELETE")
            check_integrity(target, "DB")
    except sqlite3.DatabaseError as exc:
        logger.warning("database snapshot failed: error=%s", type(exc).__name__)
        raise BackupError("DB を読み取れませんでした（DB が壊れている可能性があります）。") from exc


def _snapshot_version(snapshot: Path) -> int:
    with closing(sqlite3.connect(snapshot, autocommit=True)) as conn:
        return current_version(conn)


def _publish(temp_zip: Path, output_dir: Path) -> Path:
    """一時フォルダの ZIP を保存先にコピーする。別名で書いて内容を確かめてから、正式な名前にする。"""
    ensure_free_space(output_dir, temp_zip.stat().st_size, "保存先")
    zip_path = unique_path(output_dir, f"{ZIP_NAME_PREFIX}{datetime.now():%Y%m%d-%H%M%S}", ".zip")
    partial = zip_path.with_name(zip_path.name + ".partial")
    try:
        copy_durably(temp_zip, partial)
        if sha256_file(partial) != sha256_file(temp_zip):
            raise BackupError("保存先に書き込んだ ZIP の内容が一致しません。保存先のドライブを確認してください。")

        os.replace(partial, zip_path)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        logger.warning("backup output failed: error=%s", type(exc).__name__)
        reason = exc.strerror or type(exc).__name__
        raise BackupError(
            f"保存先に ZIP を書き込めませんでした（{reason}）。保存先のフォルダを確認してください。"
        ) from exc
    except BaseException:
        partial.unlink(missing_ok=True)
        raise

    return zip_path


def _report_git(git: GitState) -> None:
    if git.commit is None:
        say("注意: アプリの Git のコミットを確認できませんでした（ZIP には「不明」として記録します）。")

    if git.dirty:
        say(
            "注意: コミットしていない変更があります。ZIP にはソースコードを含めないため、"
            "新しい PC で同じコードを再現できない場合があります。"
        )

    if git.unpushed:
        say(
            "注意: GitHub に送信（push）していないコミットがある可能性があります。"
            "新しい PC で同じコードを再現できない場合があります。"
        )


def _report_created(zip_path: Path, manifest: Manifest) -> None:
    say(f"バックアップを作成しました: {zip_path}")
    say(f"  含めたファイル: {', '.join(file.name for file in manifest.files)}")
    say(
        "ZIP は暗号化されていません。解析結果・評価・音楽フォルダのパスなど個人のデータを含むため、"
        "安全な場所に保管してください。"
    )
    if ENV_ENTRY in manifest.names:
        say("ZIP に .env（API キーなどの設定）を含めました。ZIP を他人に渡したり、公開したりしないでください。")
    else:
        say(".env は含めていません。新しい PC では、setup.cmd の後に .env の API キーなどを設定し直してください。")
