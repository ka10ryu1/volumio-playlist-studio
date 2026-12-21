"""バックアップの ZIP から、利用者のデータを復元する。

ZIP の検査と DB の検証は専用の一時フォルダで済ませてから、データの保存先を変更する。
既存の DB は -wal / -shm を含めて退避し、復元先に古い -wal / -shm を残さない（残ると、次に開いたときに
古い WAL が適用されて DB が壊れるおそれがある）。

アプリの停止は 2 つの方法で確かめ、どちらかで起動中と分かれば中断する。

- 設定したポートでアプリが応答しないこと（`launcher.streamlit_running`）
- 既存の DB を退避先へ rename できること。Windows では SQLite が DB を開いている間は rename が失敗する。
  WSL・Linux では開いていても成功するため、ポートの確認だけになる
"""

import logging
import os
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from volumio_playlist_studio.backup.archive import (
    DATABASE_ENTRY,
    DB_BACKUP_ENTRIES,
    ENV_ENTRY,
    ArchiveLimits,
    Manifest,
    extract_files,
    read_manifest,
)
from volumio_playlist_studio.backup.common import (
    AppEnvironment,
    BackupCancelledError,
    BackupError,
    GitState,
    check_integrity,
    copy_durably,
    ensure_free_space,
    exclusive_lock,
    say,
    unique_path,
)
from volumio_playlist_studio.backup.env_file import EnvPlan, apply_env_plan, plan_env_restore, report_env_plan
from volumio_playlist_studio.storage import settings_store
from volumio_playlist_studio.storage.database import SCHEMA_VERSION, current_version

logger = logging.getLogger(__name__)

_EVACUATION_PREFIX = "before-restore-"
_DB_COMPANION_SUFFIXES = ("", "-wal", "-shm")


@dataclass(frozen=True)
class RestoreOptions:
    """復元の指定。

    Attributes:
        zip_path: 復元する ZIP。
        yes: 確認を省略する。既存のデータの置き換えには `overwrite` も必要（安全の検証は省略しない）。
        overwrite: 既存のデータを退避して置き換えることを、確認なしで認める。
        limits: ZIP を読むときの上限。
    """

    zip_path: Path
    yes: bool = False
    overwrite: bool = False
    limits: ArchiveLimits = field(default_factory=ArchiveLimits)


@dataclass(frozen=True)
class RestoreResult:
    """復元の結果。

    Attributes:
        database_path: 復元した DB のパス。
        evacuation_dir: 既存のデータを退避したフォルダ。退避するものがなければ None。
        restored_env_path: ZIP 内の .env を残したファイル。残さなかった場合は None。
    """

    database_path: Path
    evacuation_dir: Path | None
    restored_env_path: Path | None


@dataclass(frozen=True)
class _DatabaseDetails:
    schema_version: int
    music_root: str | None
    library_roots: tuple[str, ...]


@dataclass(frozen=True)
class _Prepared:
    """一時フォルダに取り出して検証した ZIP の内容。"""

    work: Path
    manifest: Manifest
    database: _DatabaseDetails
    env_plan: EnvPlan


def restore_backup(
    app: AppEnvironment,
    options: RestoreOptions,
    *,
    git: GitState,
    app_running: Callable[[int], bool],
    confirm: Callable[[str], bool],
) -> RestoreResult:
    """ZIP を検査し、データの保存先の DB と .env を復元する。

    Args:
        app: 復元先のアプリ。
        options: 復元の指定。
        git: アプリのフォルダの Git の状態（ZIP のコミットと異なれば警告する）。
        app_running: そのポートでアプリが起動しているかを返す関数。起動中なら中断する。
        confirm: 利用者に y/N で確かめる関数。

    Returns:
        復元の結果。

    Raises:
        BackupError: ZIP が不正、アプリが起動中、既存の DB を退避できないなどで中断した場合。
            DB を置き換える前に中断した場合は、復元先の既存のデータと .env を変更しない。
            DB を置き換えた後の失敗（バックアップの配置や .env の書き込み、保存先の不一致）でも送出し、
            メッセージで DB は復元済みであることと退避先を伝える。
        BackupCancelledError: 利用者が確認で中止を選んだ場合。
    """
    current = app.config()
    _ensure_stopped(app_running, current.port)
    with tempfile.TemporaryDirectory(prefix="vps-restore-") as temp:
        prepared = _prepare(app, options, Path(temp))
        # 取り込み後の .env で、アプリが次に起動したときに使う保存先を確定する
        new_env = prepared.env_plan.new_env
        db_path = app.config(None if new_env is None else new_env.decode("utf-8-sig")).database_path
        _show_summary(options.zip_path, prepared, git, db_path)
        existed = bool(_existing_files(db_path))
        _confirm(options, existed, confirm)
        # 入力を待つ間はロックを持たない（ウィンドウを閉じて終わると、ロックが残って以後の実行を妨げるため）
        with exclusive_lock(db_path.parent):
            if not existed and _existing_files(db_path):
                raise BackupError("確認の後に、復元先に別のデータが作られました。もう一度復元してください。")

            # 確認やコピーを待つ間に起動された場合に備えて、退避の直前にもう一度確かめる
            evacuation_dir = _install(prepared, db_path, lambda: _ensure_stopped(app_running, current.port))
            try:
                env_plan, restored_env_path = apply_env_plan(prepared.env_plan, app.project_root)
            except OSError as exc:
                raise _failed_after_replacement(db_path, evacuation_dir, exc) from exc

    logger.info(
        "backup restored: schema_version=%d evacuated=%s",
        prepared.database.schema_version,
        evacuation_dir.name if evacuation_dir else "none",
    )
    _verify_location(app, db_path)
    _report_restored(db_path, evacuation_dir, env_plan, restored_env_path)
    return RestoreResult(db_path, evacuation_dir, restored_env_path)


def _ensure_stopped(app_running: Callable[[int], bool], port: int) -> None:
    if app_running(port):
        raise BackupError(
            f"アプリが起動しています（ポート {port}）。「Volumio Playlist Studio」のウィンドウで Ctrl+C を押して"
            "終了してから、もう一度復元してください。"
        )


def _prepare(app: AppEnvironment, options: RestoreOptions, work: Path) -> _Prepared:
    manifest = read_manifest(options.zip_path, options.limits)
    _check_schema(manifest.schema_version)
    ensure_free_space(work, manifest.total_size, "一時フォルダ（システムのドライブ）")
    extract_files(options.zip_path, manifest, work, options.limits)
    database = _inspect_database(work / DATABASE_ENTRY, manifest.schema_version)
    archived_env = work / ENV_ENTRY
    env_plan = plan_env_restore(
        _read_optional(app.env_path), _read_optional(app.env_example_path), _read_optional(archived_env), app.environ
    )
    # API キーなどを含むため、確認の入力待ちの間に一時フォルダに残さない（内容は計画が持つ）
    archived_env.unlink(missing_ok=True)
    return _Prepared(work, manifest, database, env_plan)


def _read_optional(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def _check_schema(version: int) -> None:
    if version > SCHEMA_VERSION:
        raise BackupError(
            f"この ZIP のデータ（スキーマ {version}）は、このアプリ（スキーマ {SCHEMA_VERSION}）より新しい"
            "バージョンで作られています。アプリを更新（git pull の後に setup.cmd を実行）してから復元してください。"
        )


def _inspect_database(path: Path, expected_version: int) -> _DatabaseDetails:
    try:
        with closing(sqlite3.connect(path, autocommit=True)) as conn:
            conn.row_factory = sqlite3.Row
            check_integrity(conn, "ZIP 内の DB")
            version = current_version(conn)
            _check_schema(version)
            if version != expected_version:
                raise BackupError("ZIP 内の DB のスキーマバージョンが manifest.json の記録と一致しません。")

            rows = conn.execute("SELECT DISTINCT library_root FROM tracks ORDER BY library_root").fetchall()
            music_root = settings_store.get_str(conn, settings_store.MUSIC_ROOT_KEY)
    except sqlite3.DatabaseError as exc:
        logger.warning("archived database unreadable: error=%s", type(exc).__name__)
        raise BackupError("ZIP 内の DB を読み取れません（DB が壊れています）。") from exc

    return _DatabaseDetails(version, music_root, tuple(str(row[0]) for row in rows))


def _existing_files(db_path: Path) -> list[Path]:
    """DB 本体、-wal、-shm のうち存在するもの（DB 本体を先頭にする）。"""
    paths = (db_path.with_name(db_path.name + suffix) for suffix in _DB_COMPANION_SUFFIXES)
    return [path for path in paths if path.exists()]


def _confirm(options: RestoreOptions, existing: bool, confirm: Callable[[str], bool]) -> None:
    if existing:
        if options.overwrite:
            return

        if options.yes:
            raise BackupError("既存のデータがあります。退避して置き換える場合は --overwrite も指定してください。")

        question = "既存のデータを退避して、ZIP の内容で置き換えますか？ [y/N] "
    else:
        if options.yes:
            return

        question = "ZIP の内容を復元しますか？ [y/N] "

    if not confirm(question):
        raise BackupCancelledError("復元を中止しました。データは変更していません。")


def _install(prepared: _Prepared, db_path: Path, check_stopped: Callable[[], None]) -> Path | None:
    """検証済みの DB（とマイグレーション前のバックアップ）を復元先に置き、既存のデータを退避したフォルダを返す。

    Args:
        prepared: 一時フォルダに取り出して検証した ZIP の内容。
        db_path: 復元先の DB のパス。
        check_stopped: アプリが起動していれば BackupError を送出する関数。退避の直前に呼ぶ。
    """
    data_dir = db_path.parent
    ensure_free_space(data_dir, prepared.manifest.total_size, "データの保存先")
    backups = sorted(prepared.manifest.names & DB_BACKUP_ENTRIES)
    # 同じフォルダの一時ファイルに用意しておき、退避の直後に置き換えて、アプリが空の DB を作る隙を最小にする
    staged: dict[Path, Path] = {}
    try:
        for name, target in [(DATABASE_ENTRY, db_path), *((name, data_dir / name) for name in backups)]:
            staged[target] = unique_path(data_dir, f"{target.name}-restore", ".tmp")
            copy_durably(prepared.work / name, staged[target])

        # DB のコピーには時間がかかるため、コピーの後、退避の直前にアプリが起動していないことを確かめる
        check_stopped()
        # 同じ名前の既存のバックアップも、DB と一緒に退避する（置き換えに失敗したら一緒に元に戻す）
        conflicts = [data_dir / name for name in backups if (data_dir / name).exists()]
        evacuation_dir = _swap_database(staged[db_path], db_path, conflicts)
        try:
            for name in backups:
                os.replace(staged[data_dir / name], data_dir / name)
        except OSError as exc:
            raise _failed_after_replacement(db_path, evacuation_dir, exc) from exc
    finally:
        for path in staged.values():
            path.unlink(missing_ok=True)

    return evacuation_dir


def _failed_after_replacement(db_path: Path, evacuation_dir: Path | None, exc: OSError) -> BackupError:
    """DB を置き換えた後の失敗を、DB は復元済みであることが分かる形で伝える。"""
    logger.warning("restore failed after database replacement: error=%s", type(exc).__name__)
    evacuated = f"以前のデータは {evacuation_dir} に退避してあります。" if evacuation_dir is not None else ""
    return BackupError(
        f"DB は復元しましたが（{db_path}）、その後の処理に失敗しました（{exc.strerror or type(exc).__name__}）。"
        f"{evacuated}マイグレーション前のバックアップ（{DATABASE_ENTRY}.bak-v*）と .env が反映されていない"
        "可能性があります。復元はやり直さず、.env の設定を確認してください。"
    )


def _swap_database(staged: Path, db_path: Path, extra: list[Path]) -> Path | None:
    existing = [*_existing_files(db_path), *extra]
    evacuation_dir = _make_evacuation_dir(db_path.parent) if existing else None
    moved = _evacuate(existing, evacuation_dir) if evacuation_dir is not None else []
    try:
        os.replace(staged, db_path)
    except OSError as exc:
        logger.warning("database replacement failed: error=%s", type(exc).__name__)
        _undo(moved, evacuation_dir)
        raise BackupError("復元した DB に置き換えられませんでした。既存のデータは元に戻しました。") from exc

    return evacuation_dir


def _evacuate(existing: list[Path], evacuation_dir: Path) -> list[tuple[Path, Path]]:
    moved: list[tuple[Path, Path]] = []
    try:
        # DB 本体を最初に動かす。Windows では DB を開いているプロセスがあると、ここで失敗する
        for path in existing:
            destination = evacuation_dir / path.name
            os.replace(path, destination)
            moved.append((path, destination))
    except OSError as exc:
        logger.warning("database evacuation failed: error=%s", type(exc).__name__)
        _undo(moved, evacuation_dir)
        raise BackupError(
            "既存のデータを退避できませんでした。アプリなどが DB を使用中の可能性があります。"
            "アプリを終了してから、もう一度復元してください（データは変更していません）。"
        ) from exc

    return moved


def _make_evacuation_dir(data_dir: Path) -> Path:
    path = unique_path(data_dir, f"{_EVACUATION_PREFIX}{datetime.now():%Y%m%d-%H%M%S}")
    path.mkdir()
    return path


def _undo(moved: list[tuple[Path, Path]], evacuation_dir: Path | None) -> None:
    """退避したファイルを元の場所に戻す。"""
    failed = False
    for original, evacuated in reversed(moved):
        try:
            os.replace(evacuated, original)
        except OSError as exc:
            failed = True
            logger.error("database undo failed: file=%s error=%s", original.name, type(exc).__name__)

    if failed:
        raise BackupError(
            f"既存のデータを元に戻せませんでした。{evacuation_dir} にあるファイルを、"
            "データの保存先に手で戻してください。"
        )

    if evacuation_dir is not None:
        evacuation_dir.rmdir()


def _verify_location(app: AppEnvironment, db_path: Path) -> None:
    """復元後にアプリが実際に参照する DB が、復元した DB と一致することを確かめる。"""
    actual = app.config().database_path
    if actual.resolve() != db_path.resolve() or not db_path.is_file():
        raise BackupError(
            f"復元後にアプリが参照するデータの保存先（{actual}）が、復元先（{db_path}）と一致しません。"
            ".env の VPS_DATA_DIR と環境変数を確認してください。"
        )


def _show_summary(zip_path: Path, prepared: _Prepared, git: GitState, db_path: Path) -> None:
    manifest = prepared.manifest
    say(f"復元する ZIP: {zip_path.name}（作成日時 {manifest.created_at}）")
    say(f"  含まれるファイル: {', '.join(file.name for file in manifest.files)}")
    say(f"  データのスキーマバージョン: {manifest.schema_version}（このアプリ: {SCHEMA_VERSION}）")
    if manifest.schema_version < SCHEMA_VERSION:
        say("  古いスキーマのデータは、次に起動したときに自動で更新されます。")

    _report_commit(manifest.git_commit, git.commit)
    say(f"復元先: {db_path}")
    existing = _existing_files(db_path)
    if existing:
        # 確認の前に表示するため、置き換えが決まったように読めない書き方にする
        say(f"  既存のデータがあります（{', '.join(path.name for path in existing)}）。")
        say("  置き換える場合は、既存のデータを before-restore-<日時> フォルダに退避します。")

    _report_music_roots(prepared.database)


def _report_commit(archived: str | None, current: str | None) -> None:
    if archived is None:
        say("注意: バックアップ元のアプリのコミットは不明です（データ形式の互換性は確認済みです）。")
    elif current is None:
        say("注意: このフォルダのアプリのコミットを確認できません（データ形式の互換性は確認済みです）。")
    elif archived != current:
        say(
            f"注意: バックアップ元のアプリ（コミット {archived[:12]}）と、このフォルダのアプリ"
            f"（コミット {current[:12]}）が異なります（データ形式の互換性は確認済みです）。"
        )


def _report_music_roots(database: _DatabaseDetails) -> None:
    say("音楽フォルダ（この PC でも、1 文字も違わない同じ表記で指定してください）:")
    if database.music_root is not None:
        say(f"  画面で指定していたフォルダ: {database.music_root}")

    for root in database.library_roots:
        if root != database.music_root:
            say(f"  解析結果が記録されているフォルダ: {root}")

    if database.music_root is None and not database.library_roots:
        say("  （記録されていません）")


def _report_restored(
    db_path: Path, evacuation_dir: Path | None, env_plan: EnvPlan, restored_env_path: Path | None
) -> None:
    say("")
    say(f"復元しました: {db_path}")
    if evacuation_dir is not None:
        say(f"  以前のデータは {evacuation_dir} に退避しました。問題がなければ削除できます。")

    report_env_plan(env_plan, restored_env_path)
    say("")
    say("次のことを確認してください。")
    say(
        "- 音楽フォルダは、上に表示した旧 PC と同じ表記で指定してください。表記が違うと別のライブラリとして"
        "扱われ、全曲が再解析になり、これまでの評価などが表示されません。"
    )
    say("- この PC から音楽フォルダ（SMB 共有）を開けること、Volumio の接続先、LAN の IP アドレスの設定。")
    say("- start.cmd で起動し、画面にデータが表示されること。")
