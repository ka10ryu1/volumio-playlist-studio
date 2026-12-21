"""バックアップ・復元（backup パッケージ）の round-trip と、復元先の既存データ・停止確認・同時実行のテスト。

データはすべてテスト内で作る架空のもの。ZIP の形式の検査は test_backup_archive.py、
.env の扱いは test_backup_env.py、コマンドラインと Windows の入口は test_backup_cli.py にある。
"""

import hashlib
import os
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import BinaryIO

import pytest
from dotenv import dotenv_values

from volumio_playlist_studio import config
from volumio_playlist_studio.backup import restore as restore_module
from volumio_playlist_studio.backup.archive import MANIFEST_NAME, ArchiveLimits, Manifest
from volumio_playlist_studio.backup.common import (
    LOCK_FILENAME,
    AppEnvironment,
    BackupCancelledError,
    BackupError,
    GitState,
    exclusive_lock,
)
from volumio_playlist_studio.backup.create import BackupOptions, create_backup
from volumio_playlist_studio.backup.env_file import EnvPlan, apply_env_plan
from volumio_playlist_studio.backup.restore import RestoreOptions, RestoreResult, restore_backup
from volumio_playlist_studio.storage import settings_store
from volumio_playlist_studio.storage.database import SCHEMA_VERSION, connect, transaction, utc_now

ROOT = Path(__file__).resolve().parents[1]
OLD_MUSIC_ROOT = "//nas.example/music"
GIT = GitState(commit="a" * 40)


def make_app(base: Path, name: str, **environ: str) -> AppEnvironment:
    """架空のアプリのフォルダ（.env.example はリポジトリのものを使う）。データの保存先は既定で一時フォルダ。"""
    root = base / name
    root.mkdir()
    (root / ".env.example").write_bytes((ROOT / ".env.example").read_bytes())
    # 既定の保存先（リポジトリ直下の data）を使わないよう、必ず一時フォルダを指定する
    environ.setdefault("VPS_DATA_DIR", str(root / "data"))
    return AppEnvironment(root, environ)


def make_database(
    path: Path, titles: tuple[str, ...] = ("架空の曲 1", "架空の曲 2"), music_root: str = OLD_MUSIC_ROOT
) -> None:
    conn = connect(path)
    try:
        with transaction(conn):
            settings_store.set_value(conn, settings_store.MUSIC_ROOT_KEY, music_root)
            for number, title in enumerate(titles, start=1):
                conn.execute(
                    "INSERT INTO tracks (library_root, rel_path, title, file_size, mtime_ns, first_seen_at, updated_at)"
                    " VALUES (?, ?, ?, 1, 1, ?, ?)",
                    (music_root, f"album/{number:02}.flac", title, utc_now(), utc_now()),
                )
    finally:
        conn.close()


def track_titles(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT title FROM tracks ORDER BY id")]


def never_running(_port: int) -> bool:
    return False


def always_running(_port: int) -> bool:
    return True


def refuse(_question: str) -> bool:
    return False


def accept(_question: str) -> bool:
    return True


def backup(
    app: AppEnvironment, output: Path, *, app_running: Callable[[int], bool] = never_running, **options: bool
) -> Path:
    output.mkdir(exist_ok=True)
    return create_backup(app, BackupOptions(output, **options), git=GIT, app_running=app_running)


def restore(  # noqa: PLR0913 - 復元の指定と差し替える関数を、テストごとに必要なものだけ渡す
    app: AppEnvironment,
    zip_path: Path,
    *,
    yes: bool = False,
    overwrite: bool = False,
    limits: ArchiveLimits | None = None,
    app_running: Callable[[int], bool] = never_running,
    confirm: Callable[[str], bool] = refuse,
) -> RestoreResult:
    options = RestoreOptions(zip_path, yes=yes, overwrite=overwrite, limits=limits or ArchiveLimits())
    return restore_backup(app, options, git=GIT, app_running=app_running, confirm=confirm)


@pytest.fixture
def old_app(tmp_path: Path) -> AppEnvironment:
    app = make_app(tmp_path, "old-pc")
    make_database(app.config().database_path)
    return app


@pytest.fixture
def new_app(tmp_path: Path) -> AppEnvironment:
    return make_app(tmp_path, "new-pc")


def test_round_trip_restores_content_and_hashes(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path
) -> None:
    zip_path = backup(old_app, tmp_path / "out")

    assert zip_path.parent == tmp_path / "out"
    assert zip_path.name.startswith("volumio-playlist-studio-backup-")
    assert zip_path.suffix == ".zip"
    with zipfile.ZipFile(zip_path) as archive:
        assert sorted(archive.namelist()) == [MANIFEST_NAME, "studio.sqlite3"]
        manifest = Manifest.from_json(archive.read(MANIFEST_NAME))
        archived_db = archive.read("studio.sqlite3")

    assert manifest.schema_version == SCHEMA_VERSION
    assert manifest.git_commit == "a" * 40
    assert manifest.files[0].sha256 == hashlib.sha256(archived_db).hexdigest()
    assert manifest.files[0].size == len(archived_db)

    result = restore(new_app, zip_path, yes=True)

    assert result.database_path == new_app.config().database_path
    assert result.evacuation_dir is None
    assert hashlib.sha256(result.database_path.read_bytes()).hexdigest() == manifest.files[0].sha256
    assert track_titles(result.database_path) == ["架空の曲 1", "架空の曲 2"]
    conn = connect(result.database_path)
    try:
        assert settings_store.get_str(conn, settings_store.MUSIC_ROOT_KEY) == OLD_MUSIC_ROOT
    finally:
        conn.close()


def test_manifest_has_no_user_paths_or_secrets(old_app: AppEnvironment, tmp_path: Path) -> None:
    old_app.env_path.write_text("TYPESAFE_API_KEY=ts-secret-value\n", encoding="utf-8")

    zip_path = backup(old_app, tmp_path / "out", include_env=True)

    with zipfile.ZipFile(zip_path) as archive:
        manifest_text = archive.read(MANIFEST_NAME).decode("utf-8")

    assert "ts-secret-value" not in manifest_text
    assert str(tmp_path) not in manifest_text
    assert old_app.project_root.name not in manifest_text


def test_archived_database_is_single_consistent_file(old_app: AppEnvironment, tmp_path: Path) -> None:
    # WAL に未反映の書き込みが残った状態でも、backup API でその内容を含む 1 ファイルを作る
    conn = connect(old_app.config().database_path)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    with transaction(conn):
        conn.execute("UPDATE tracks SET title = '更新した架空の曲' WHERE id = 1")

    try:
        assert old_app.config().database_path.with_name("studio.sqlite3-wal").stat().st_size > 0
        zip_path = backup(old_app, tmp_path / "out")
    finally:
        conn.close()

    extracted = tmp_path / "extracted.sqlite3"
    with zipfile.ZipFile(zip_path) as archive:
        extracted.write_bytes(archive.read("studio.sqlite3"))

    assert track_titles(extracted) == ["更新した架空の曲", "架空の曲 2"]
    with closing(sqlite3.connect(extracted)) as check:
        assert check.execute("PRAGMA journal_mode").fetchone()[0] == "delete"

    assert not extracted.with_name("extracted.sqlite3-wal").exists()


def test_backup_requires_database(new_app: AppEnvironment, tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="バックアップするデータ"):
        backup(new_app, tmp_path / "out")

    assert list((tmp_path / "out").iterdir()) == []


def test_backup_rejects_missing_output_dir(old_app: AppEnvironment, tmp_path: Path) -> None:
    options = BackupOptions(tmp_path / "missing")

    with pytest.raises(BackupError, match="保存先のフォルダが見つかりません"):
        create_backup(old_app, options, git=GIT, app_running=never_running)


def test_backup_rejects_output_inside_app_folder(old_app: AppEnvironment) -> None:
    # Git に混入しないよう、アプリのフォルダ（データの保存先を含む）には保存しない
    with pytest.raises(BackupError, match="アプリのフォルダの外"):
        backup(old_app, old_app.project_root / "data")


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="書き込み権限をフォルダの属性で拒否できる環境が必要")
def test_backup_fails_cleanly_when_output_is_not_writable(old_app: AppEnvironment, tmp_path: Path) -> None:
    output = tmp_path / "read-only"
    output.mkdir()
    output.chmod(0o500)
    try:
        with pytest.raises(BackupError, match="保存先に ZIP を書き込めませんでした"):
            backup(old_app, output)

        assert list(output.iterdir()) == []
    finally:
        output.chmod(0o700)

    # 失敗してもロックは残さない
    assert not (old_app.config().data_dir / LOCK_FILENAME).exists()


def test_backup_discards_partial_zip_when_copy_is_corrupted(
    old_app: AppEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = shutil.copyfileobj

    def corrupting_copy(src: BinaryIO, dst: BinaryIO, length: int = 0) -> None:
        # 保存先（NAS など）への書き込みが化けた場合を再現する
        original(src, dst, length)
        dst.write(b"broken")

    monkeypatch.setattr(shutil, "copyfileobj", corrupting_copy)

    with pytest.raises(BackupError, match="内容が一致しません"):
        backup(old_app, tmp_path / "out")

    assert list((tmp_path / "out").iterdir()) == []


def test_backup_does_not_overwrite_existing_zip(old_app: AppEnvironment, tmp_path: Path) -> None:
    first = backup(old_app, tmp_path / "out")
    first_bytes = first.read_bytes()
    first.with_name(first.name.removesuffix(".zip") + "-2.zip").touch()

    second = backup(old_app, tmp_path / "out")

    # 同じ秒に作っても、既存の ZIP を上書きしない
    assert second != first
    assert first.read_bytes() == first_bytes
    assert not list((tmp_path / "out").glob("*.partial"))


def test_backup_while_app_is_running_warns_and_continues(
    old_app: AppEnvironment, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = backup(old_app, tmp_path / "out", app_running=always_running)

    assert zip_path.is_file()
    assert "この後にアプリで変更した内容は ZIP に含まれません" in capsys.readouterr().out


def test_backup_excludes_env_by_default(old_app: AppEnvironment, tmp_path: Path) -> None:
    old_app.env_path.write_text("TYPESAFE_API_KEY=ts-secret-value\n", encoding="utf-8")

    zip_path = backup(old_app, tmp_path / "out")

    with zipfile.ZipFile(zip_path) as archive:
        assert ".env" not in archive.namelist()
        assert all(b"ts-secret-value" not in archive.read(name) for name in archive.namelist())


def test_backup_includes_env_only_when_requested(
    old_app: AppEnvironment, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old_app.env_path.write_text("TYPESAFE_API_KEY=ts-secret-value\n", encoding="utf-8")

    zip_path = backup(old_app, tmp_path / "out", include_env=True)

    with zipfile.ZipFile(zip_path) as archive:
        assert archive.read(".env") == b"TYPESAFE_API_KEY=ts-secret-value\n"

    out = capsys.readouterr().out
    assert "ts-secret-value" not in out
    assert "暗号化されていません" in out


def test_backup_skips_missing_env_with_notice(
    old_app: AppEnvironment, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = backup(old_app, tmp_path / "out", include_env=True)

    with zipfile.ZipFile(zip_path) as archive:
        assert ".env" not in archive.namelist()

    assert ".env がないため" in capsys.readouterr().out


def test_db_backups_are_included_only_when_requested(old_app: AppEnvironment, tmp_path: Path) -> None:
    data_dir = old_app.config().data_dir
    (data_dir / "studio.sqlite3.bak-v3").write_bytes(b"old schema backup")
    (data_dir / "studio.sqlite3.bak-vX").write_bytes(b"not a migration backup")

    default_zip = backup(old_app, tmp_path / "default")
    with_backups = backup(old_app, tmp_path / "with-backups", include_db_backups=True)

    with zipfile.ZipFile(default_zip) as archive:
        assert "studio.sqlite3.bak-v3" not in archive.namelist()

    with zipfile.ZipFile(with_backups) as archive:
        assert sorted(archive.namelist()) == [MANIFEST_NAME, "studio.sqlite3", "studio.sqlite3.bak-v3"]


def test_restore_places_db_backups_and_evacuates_same_name(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path
) -> None:
    (old_app.config().data_dir / "studio.sqlite3.bak-v3").write_bytes(b"from old pc")
    zip_path = backup(old_app, tmp_path / "out", include_db_backups=True)
    data_dir = new_app.config().data_dir
    data_dir.mkdir()
    (data_dir / "studio.sqlite3.bak-v3").write_bytes(b"from new pc")

    result = restore(new_app, zip_path, yes=True)

    assert (data_dir / "studio.sqlite3.bak-v3").read_bytes() == b"from old pc"
    assert result.evacuation_dir is not None
    assert (result.evacuation_dir / "studio.sqlite3.bak-v3").read_bytes() == b"from new pc"
    assert not list(data_dir.glob("*.tmp"))


def test_restore_with_existing_data_requires_explicit_overwrite(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    existing = new_app.config().database_path
    make_database(existing, titles=("新しい PC の架空の曲",))
    before = existing.read_bytes()

    with pytest.raises(BackupError, match="--overwrite"):
        restore(new_app, zip_path, yes=True)

    assert existing.read_bytes() == before

    capsys.readouterr()
    with pytest.raises(BackupCancelledError):
        restore(new_app, zip_path, confirm=refuse)

    assert existing.read_bytes() == before
    assert not (existing.parent / LOCK_FILENAME).exists()
    # 確認の前の表示は、置き換えが決まったようには読めない（断った場合は何も退避しない）
    out = capsys.readouterr().out
    assert "置き換える場合は、既存のデータを before-restore-<日時> フォルダに退避します" in out
    assert "退避してから置き換えます" not in out
    assert not list(existing.parent.glob("before-restore-*"))


def test_restore_evacuates_existing_db_with_wal_and_shm(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path
) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    existing = new_app.config().database_path
    make_database(existing, titles=("新しい PC の架空の曲",))
    before = existing.read_bytes()
    wal = existing.with_name("studio.sqlite3-wal")
    shm = existing.with_name("studio.sqlite3-shm")
    wal.write_bytes(b"stale wal")
    shm.write_bytes(b"stale shm")

    result = restore(new_app, zip_path, confirm=accept)

    # 古い -wal / -shm を復元先に残さない（残ると次に開いたときに古い WAL が適用される）
    assert not wal.exists()
    assert not shm.exists()
    assert result.evacuation_dir is not None
    assert result.evacuation_dir.parent == existing.parent
    assert (result.evacuation_dir / "studio.sqlite3").read_bytes() == before
    assert (result.evacuation_dir / "studio.sqlite3-wal").read_bytes() == b"stale wal"
    assert (result.evacuation_dir / "studio.sqlite3-shm").read_bytes() == b"stale shm"
    assert track_titles(existing) == ["架空の曲 1", "架空の曲 2"]


def test_restore_with_overwrite_needs_no_confirmation(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path
) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    make_database(new_app.config().database_path, titles=("新しい PC の架空の曲",))

    restore(new_app, zip_path, overwrite=True, confirm=refuse)

    assert track_titles(new_app.config().database_path) == ["架空の曲 1", "架空の曲 2"]


def test_restore_without_existing_data_asks_once(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path
) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    questions: list[str] = []

    def answer(question: str) -> bool:
        questions.append(question)
        return False

    with pytest.raises(BackupCancelledError):
        restore(new_app, zip_path, confirm=answer)

    assert questions == ["ZIP の内容を復元しますか？ [y/N] "]
    assert not new_app.config().database_path.exists()


def test_restore_aborts_while_app_is_running(old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    existing = new_app.config().database_path
    make_database(existing, titles=("新しい PC の架空の曲",))
    before = existing.read_bytes()

    with pytest.raises(BackupError, match="アプリが起動しています"):
        restore(new_app, zip_path, app_running=always_running, overwrite=True)

    assert existing.read_bytes() == before


def test_restore_rechecks_app_after_confirmation(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path
) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    started = False

    def start_app(_question: str) -> bool:
        nonlocal started
        started = True
        return True

    with pytest.raises(BackupError, match="アプリが起動しています"):
        restore(new_app, zip_path, confirm=start_app, app_running=lambda _port: started)

    assert not new_app.config().database_path.exists()


def test_restore_aborts_when_db_is_in_use(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows では DB を開いている接続があると rename が失敗する。WSL・Linux では成功するため、失敗を再現する
    zip_path = backup(old_app, tmp_path / "out")
    existing = new_app.config().database_path
    make_database(existing, titles=("新しい PC の架空の曲",))
    before = existing.read_bytes()
    real_replace = os.replace

    def replace_locked(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src) == existing:
            raise PermissionError(13, "The process cannot access the file because it is being used")

        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace_locked)

    with pytest.raises(BackupError, match="使用中の可能性があります"):
        restore(new_app, zip_path, overwrite=True)

    assert existing.read_bytes() == before
    assert sorted(path.name for path in existing.parent.iterdir()) == ["studio.sqlite3"]


def test_restore_undoes_partial_evacuation(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    existing = new_app.config().database_path
    make_database(existing, titles=("新しい PC の架空の曲",))
    before = existing.read_bytes()
    wal = existing.with_name("studio.sqlite3-wal")
    wal.write_bytes(b"current wal")
    real_replace = os.replace

    def replace_wal_locked(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src) == wal:
            raise PermissionError(13, "locked")

        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace_wal_locked)

    with pytest.raises(BackupError, match="使用中の可能性があります"):
        restore(new_app, zip_path, overwrite=True)

    assert existing.read_bytes() == before
    assert wal.read_bytes() == b"current wal"
    assert sorted(path.name for path in existing.parent.iterdir()) == ["studio.sqlite3", "studio.sqlite3-wal"]


def test_restore_puts_back_evacuated_db_when_replacement_fails(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    existing = new_app.config().database_path
    make_database(existing, titles=("新しい PC の架空の曲",))
    before = existing.read_bytes()
    shm = existing.with_name("studio.sqlite3-shm")
    shm.write_bytes(b"current shm")
    real_replace = os.replace

    def replace_fails_for_staged(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src).name.endswith(".tmp") and Path(dst) == existing:
            raise OSError(5, "I/O error")

        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace_fails_for_staged)

    with pytest.raises(BackupError, match="既存のデータは元に戻しました"):
        restore(new_app, zip_path, overwrite=True)

    assert existing.read_bytes() == before
    assert shm.read_bytes() == b"current shm"
    # 一時ファイルと空の退避フォルダを残さない
    assert sorted(path.name for path in existing.parent.iterdir()) == ["studio.sqlite3", "studio.sqlite3-shm"]


def test_restore_reports_when_evacuated_db_cannot_be_put_back(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    existing = new_app.config().database_path
    make_database(existing, titles=("新しい PC の架空の曲",))
    before = existing.read_bytes()
    real_replace = os.replace

    def replace_fails_after_evacuation(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst) == existing:
            raise OSError(5, "I/O error")

        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace_fails_after_evacuation)

    with pytest.raises(BackupError, match="元に戻せませんでした") as raised:
        restore(new_app, zip_path, overwrite=True)

    evacuated = [path for path in existing.parent.iterdir() if path.name.startswith("before-restore-")]
    assert len(evacuated) == 1
    assert str(evacuated[0]) in str(raised.value)
    assert (evacuated[0] / "studio.sqlite3").read_bytes() == before


def test_restore_shows_music_folders(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = connect(old_app.config().database_path)
    with transaction(conn):
        conn.execute(
            "INSERT INTO tracks (library_root, rel_path, file_size, mtime_ns, first_seen_at, updated_at)"
            " VALUES ('Z:/Music', 'old.flac', 1, 1, ?, ?)",
            (utc_now(), utc_now()),
        )

    conn.close()
    zip_path = backup(old_app, tmp_path / "out")
    capsys.readouterr()

    restore(new_app, zip_path, yes=True)

    out = capsys.readouterr().out
    assert f"画面で指定していたフォルダ: {OLD_MUSIC_ROOT}" in out
    assert "解析結果が記録されているフォルダ: Z:/Music" in out
    assert f"解析結果が記録されているフォルダ: {OLD_MUSIC_ROOT}" not in out


def test_restore_warns_on_commit_mismatch_or_unknown(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    unknown_zip = create_backup(
        old_app, BackupOptions(tmp_path / "out"), git=GitState(commit=None), app_running=never_running
    )
    capsys.readouterr()

    options = RestoreOptions(zip_path, yes=True, overwrite=True)
    restore_backup(new_app, options, git=GitState(commit="b" * 40), app_running=never_running, confirm=refuse)
    assert "が異なります" in capsys.readouterr().out

    restore_backup(new_app, options, git=GitState(commit=None), app_running=never_running, confirm=refuse)
    assert "このフォルダのアプリのコミットを確認できません" in capsys.readouterr().out

    options = RestoreOptions(unknown_zip, yes=True, overwrite=True)
    restore_backup(new_app, options, git=GIT, app_running=never_running, confirm=refuse)
    assert "バックアップ元のアプリのコミットは不明です" in capsys.readouterr().out

    restore_backup(
        new_app, RestoreOptions(zip_path, yes=True, overwrite=True), git=GIT, app_running=never_running, confirm=refuse
    )
    assert "注意:" not in capsys.readouterr().out


def test_backup_and_restore_are_mutually_exclusive(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path
) -> None:
    zip_path = backup(old_app, tmp_path / "out")

    with (
        exclusive_lock(old_app.config().data_dir),
        pytest.raises(BackupError, match="別のバックアップまたは復元を実行中"),
    ):
        backup(old_app, tmp_path / "out")

    with exclusive_lock(new_app.config().data_dir):
        with pytest.raises(BackupError, match="別のバックアップまたは復元を実行中"):
            restore(new_app, zip_path, yes=True)

        assert not new_app.config().database_path.exists()

    # 実行中のものが終わればロックは消え、次の実行ができる
    assert not (new_app.config().data_dir / LOCK_FILENAME).exists()
    restore(new_app, zip_path, yes=True)


@pytest.fixture
def no_default_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """VPS_DATA_DIR の環境変数を使わないテストで、既定の保存先（リポジトリ直下の data）を使わないようにする。"""
    default = tmp_path / "default-data"
    monkeypatch.setattr(config, "DEFAULT_DATA_DIR", default)
    return default


def env_file_values(env_path: Path) -> dict[str, str]:
    return {key: value for key, value in dotenv_values(env_path).items() if value is not None}


def test_restored_location_matches_what_app_will_use(
    old_app: AppEnvironment, tmp_path: Path, no_default_data_dir: Path
) -> None:
    # 環境変数ではなく、編集済みの .env の VPS_DATA_DIR で保存先を決めている PC
    custom = tmp_path / "custom-data"
    new_app = AppEnvironment(make_app(tmp_path, "new-pc").project_root, {})
    new_app.env_path.write_text(f"VPS_DATA_DIR={custom}\n", encoding="utf-8")
    old_app.env_path.write_text(f"VPS_DATA_DIR={tmp_path / 'old-only'}\n", encoding="utf-8")
    zip_path = backup(old_app, tmp_path / "out", include_env=True)

    result = restore(new_app, zip_path, yes=True)

    assert result.database_path == custom / "studio.sqlite3"
    # アプリの起動時と同じく .env を読んで決まる保存先と一致する
    assert config.load_app_config(env_file_values(new_app.env_path)).database_path == result.database_path
    assert track_titles(result.database_path) == ["架空の曲 1", "架空の曲 2"]
    assert not (tmp_path / "old-only").exists()
    assert not no_default_data_dir.exists()


def test_restore_fails_when_app_would_use_another_location(
    old_app: AppEnvironment, tmp_path: Path, no_default_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 復元の途中で別のプロセスが .env の保存先を書き換えた場合を再現する
    zip_path = backup(old_app, tmp_path / "out")
    new_app = AppEnvironment(make_app(tmp_path, "new-pc").project_root, {})
    new_app.env_path.write_text(f"VPS_DATA_DIR={tmp_path / 'custom-data'}\n", encoding="utf-8")

    def apply_then_changed(plan: EnvPlan, project_root: Path) -> tuple[EnvPlan, Path | None]:
        restored = apply_env_plan(plan, project_root)
        new_app.env_path.write_text(f"VPS_DATA_DIR={tmp_path / 'elsewhere'}\n", encoding="utf-8")
        return restored

    monkeypatch.setattr(restore_module, "apply_env_plan", apply_then_changed)

    with pytest.raises(BackupError, match="一致しません"):
        restore(new_app, zip_path, yes=True)

    assert not no_default_data_dir.exists()


def test_restore_checks_free_space(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path = backup(old_app, tmp_path / "out")
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: usage._replace(free=10))

    with pytest.raises(BackupError, match="空き容量が足りません"):
        restore(new_app, zip_path, yes=True)

    with pytest.raises(BackupError, match="空き容量が足りません"):
        backup(old_app, tmp_path / "out")


def test_restore_respects_archive_limits(old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path) -> None:
    zip_path = backup(old_app, tmp_path / "out")

    with pytest.raises(BackupError, match="展開後の合計サイズが上限"):
        restore(new_app, zip_path, yes=True, limits=ArchiveLimits(max_total_bytes=100))

    assert not new_app.config().database_path.exists()


def test_backup_rejects_corrupted_database(old_app: AppEnvironment, tmp_path: Path) -> None:
    db = old_app.config().database_path
    with closing(sqlite3.connect(db, autocommit=True)) as conn:
        # 索引の定義だけを別の列に書き換え、索引の内容と表が食い違う DB を作る
        conn.execute("PRAGMA writable_schema = ON")
        conn.execute(
            "UPDATE sqlite_schema SET sql = 'CREATE INDEX idx_tracks_quick_hash ON tracks (title)'"
            " WHERE name = 'idx_tracks_quick_hash'"
        )

    with pytest.raises(BackupError, match="整合性の検証に失敗"):
        backup(old_app, tmp_path / "out")

    db.write_bytes(b"not a database" * 100)
    with pytest.raises(BackupError, match="DB を読み取れませんでした"):
        backup(old_app, tmp_path / "out")

    assert list((tmp_path / "out").iterdir()) == []


def test_backup_warns_about_code_not_on_github(
    old_app: AppEnvironment, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "out").mkdir()
    state = GitState(commit="a" * 40, dirty=True, unpushed=True)

    create_backup(old_app, BackupOptions(tmp_path / "out"), git=state, app_running=never_running)

    out = capsys.readouterr().out
    assert "コミットしていない変更があります" in out
    assert "送信（push）していないコミット" in out


def test_restore_reports_when_no_music_folder_is_recorded(
    new_app: AppEnvironment, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_app = make_app(tmp_path, "empty-pc")
    connect(empty_app.config().database_path).close()
    zip_path = backup(empty_app, tmp_path / "out")

    restore(new_app, zip_path, yes=True)

    assert "（記録されていません）" in capsys.readouterr().out


def test_restore_rechecks_app_after_copying_database(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path
) -> None:
    # DB の一時ファイルへのコピー中にアプリが起動した場合も、退避の前に中断する
    zip_path = backup(old_app, tmp_path / "out")
    existing = new_app.config().database_path
    make_database(existing, titles=("新しい PC の架空の曲",))
    before = existing.read_bytes()

    def started_during_copy(_port: int) -> bool:
        return any(existing.parent.glob("*-restore.tmp"))

    with pytest.raises(BackupError, match="アプリが起動しています"):
        restore(new_app, zip_path, overwrite=True, app_running=started_during_copy)

    assert existing.read_bytes() == before
    assert sorted(path.name for path in existing.parent.iterdir()) == ["studio.sqlite3"]


def test_restore_reports_failure_after_database_replacement(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_app.env_path.write_text("TYPESAFE_API_KEY=ts-old-secret\n", encoding="utf-8")
    zip_path = backup(old_app, tmp_path / "out", include_env=True)
    existing = new_app.config().database_path
    make_database(existing, titles=("新しい PC の架空の曲",))
    real_replace = os.replace

    def env_write_fails(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst) == new_app.env_path:
            raise OSError(28, "No space left on device")

        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", env_write_fails)

    with pytest.raises(BackupError, match="DB は復元しましたが") as raised:
        restore(new_app, zip_path, overwrite=True)

    # 「何も変わっていない」と誤解させず、退避先と .env の未反映を伝える
    (evacuated,) = [path for path in existing.parent.iterdir() if path.name.startswith("before-restore-")]
    assert str(evacuated) in str(raised.value)
    assert ".env" in str(raised.value)
    assert track_titles(existing) == ["架空の曲 1", "架空の曲 2"]
    assert track_titles(evacuated / "studio.sqlite3") == ["新しい PC の架空の曲"]
    assert not new_app.env_path.exists()
    assert not list(existing.parent.glob("*.tmp"))


def test_restore_reports_failure_placing_db_backups(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (old_app.config().data_dir / "studio.sqlite3.bak-v3").write_bytes(b"from old pc")
    zip_path = backup(old_app, tmp_path / "out", include_db_backups=True)
    real_replace = os.replace

    def backup_placement_fails(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).name == "studio.sqlite3.bak-v3":
            raise OSError(5, "I/O error")

        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", backup_placement_fails)

    with pytest.raises(BackupError, match="DB は復元しましたが"):
        restore(new_app, zip_path, yes=True)

    data_dir = new_app.config().data_dir
    assert track_titles(data_dir / "studio.sqlite3") == ["架空の曲 1", "架空の曲 2"]
    assert sorted(path.name for path in data_dir.iterdir()) == ["studio.sqlite3"]


def test_failed_replacement_also_puts_back_same_name_db_backup(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (old_app.config().data_dir / "studio.sqlite3.bak-v3").write_bytes(b"from old pc")
    zip_path = backup(old_app, tmp_path / "out", include_db_backups=True)
    existing = new_app.config().database_path
    make_database(existing, titles=("新しい PC の架空の曲",))
    before = existing.read_bytes()
    (existing.parent / "studio.sqlite3.bak-v3").write_bytes(b"from new pc")
    real_replace = os.replace

    def replace_fails_for_staged(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src).name.endswith(".tmp") and Path(dst) == existing:
            raise OSError(5, "I/O error")

        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace_fails_for_staged)

    with pytest.raises(BackupError, match="既存のデータは元に戻しました"):
        restore(new_app, zip_path, overwrite=True)

    assert existing.read_bytes() == before
    assert (existing.parent / "studio.sqlite3.bak-v3").read_bytes() == b"from new pc"
    assert sorted(path.name for path in existing.parent.iterdir()) == ["studio.sqlite3", "studio.sqlite3.bak-v3"]


def test_restore_holds_no_lock_or_env_copy_while_waiting_for_answer(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 入力待ちのままウィンドウを閉じても、ロックと平文の .env の写しが残らないようにする
    old_app.env_path.write_text("TYPESAFE_API_KEY=ts-old-secret\n", encoding="utf-8")
    zip_path = backup(old_app, tmp_path / "out", include_env=True)
    system_temp = tmp_path / "system-temp"
    system_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(system_temp))
    seen: dict[str, object] = {}

    def inspect_while_waiting(_question: str) -> bool:
        seen["lock"] = (new_app.config().data_dir / LOCK_FILENAME).exists()
        seen["env_copies"] = [path.name for path in system_temp.rglob(".env*")]
        seen["work_dirs"] = [path.name for path in system_temp.iterdir()]
        return True

    restore(new_app, zip_path, confirm=inspect_while_waiting)

    assert seen["lock"] is False
    assert seen["env_copies"] == []
    assert seen["work_dirs"] != []
    assert track_titles(new_app.config().database_path) == ["架空の曲 1", "架空の曲 2"]


def test_restore_aborts_when_data_appears_after_confirmation(
    old_app: AppEnvironment, new_app: AppEnvironment, tmp_path: Path
) -> None:
    # 確認の時点でなかったデータは、置き換えの同意を得ていないため退避しない
    zip_path = backup(old_app, tmp_path / "out")
    existing = new_app.config().database_path

    def created_meanwhile(_question: str) -> bool:
        make_database(existing, titles=("確認の後にできた架空の曲",))
        return True

    with pytest.raises(BackupError, match="確認の後に、復元先に別のデータが作られました"):
        restore(new_app, zip_path, confirm=created_meanwhile)

    assert track_titles(existing) == ["確認の後にできた架空の曲"]
    assert sorted(path.name for path in existing.parent.iterdir()) == ["studio.sqlite3"]
