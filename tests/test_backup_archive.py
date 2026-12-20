"""バックアップの ZIP の検査（許可リスト、エントリの種類、manifest、ハッシュ、上限、DB の検証）のテスト。

不正な ZIP は 1 つでも問題があれば全体を拒否し、復元先の既存のデータと .env を変更しないことを確かめる。
"""

import hashlib
import json
import sqlite3
import stat
import struct
import zipfile
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import pytest
from test_backup import make_app, make_database, restore

from volumio_playlist_studio.backup.archive import APP_ID, FORMAT_VERSION, MANIFEST_NAME, ArchiveLimits
from volumio_playlist_studio.backup.common import AppEnvironment, BackupError
from volumio_playlist_studio.storage.database import SCHEMA_VERSION

ZipEntry = tuple[str | zipfile.ZipInfo, bytes]


def manifest_bytes(contents: dict[str, bytes], schema_version: int, overrides: dict[str, object]) -> bytes:
    data: dict[str, object] = {
        "app_id": APP_ID,
        "format_version": FORMAT_VERSION,
        "schema_version": schema_version,
        "created_at": "2026-01-01T00:00:00+00:00",
        "git_commit": None,
        "files": [
            {"name": name, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
            for name, content in contents.items()
        ],
    }
    data.update(overrides)
    return json.dumps(data).encode("utf-8")


def build_zip(  # noqa: PLR0913 - 不正な ZIP の作り方をテストごとに指定する
    path: Path,
    contents: dict[str, bytes],
    *,
    schema_version: int = SCHEMA_VERSION,
    entries: Sequence[ZipEntry] | None = None,
    extra: Sequence[ZipEntry] = (),
    manifest: bytes | None = None,
    overrides: dict[str, object] | None = None,
) -> Path:
    """Manifest に contents を記録した ZIP を作る。

    entries を指定すると contents の代わりにそのエントリを入れ、extra はその後に追加する。
    overrides は manifest の項目を上書きする。
    """
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(MANIFEST_NAME, manifest or manifest_bytes(contents, schema_version, overrides or {}))
        for name, content in [*(entries if entries is not None else contents.items()), *extra]:
            archive.writestr(name, content)

    return path


def entry_info(name: str, mode: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.external_attr = mode << 16
    return info


def patch_central_directory(data: bytes, name: bytes, offset: int, value: int) -> bytes:
    """中央ディレクトリのそのエントリの 2 バイトの項目を書き換える（zipfile では書けない ZIP を作るため）。"""
    position = 0
    while (position := data.find(b"PK\x01\x02", position + 1)) != -1:
        name_length = struct.unpack_from("<H", data, position + 28)[0]
        if data[position + 46 : position + 46 + name_length] == name:
            return data[: position + offset] + struct.pack("<H", value) + data[position + offset + 2 :]

    raise AssertionError("entry not found")


@pytest.fixture
def database_bytes(tmp_path: Path) -> bytes:
    path = tmp_path / "archived.sqlite3"
    make_database(path)
    return path.read_bytes()


@pytest.fixture
def target(tmp_path: Path) -> AppEnvironment:
    """既存のデータと編集済みの .env がある復元先。"""
    app = make_app(tmp_path, "new-pc")
    make_database(app.config().database_path, titles=("新しい PC の架空の曲",))
    app.env_path.write_text("TYPESAFE_API_KEY=ts-new-pc\n", encoding="utf-8")
    return app


def assert_rejected(app: AppEnvironment, zip_path: Path, match: str, limits: ArchiveLimits | None = None) -> None:
    """ZIP 全体が拒否され、復元先のファイルが何も変わらないことを確かめる。"""
    data_dir = app.config().data_dir
    before = {path.name: path.read_bytes() for path in data_dir.iterdir()}
    env_before = app.env_path.read_bytes()
    root_before = sorted(path.name for path in app.project_root.iterdir())

    with pytest.raises(BackupError, match=match):
        restore(app, zip_path, overwrite=True, limits=limits or ArchiveLimits())

    assert {path.name: path.read_bytes() for path in data_dir.iterdir()} == before
    assert app.env_path.read_bytes() == env_before
    assert sorted(path.name for path in app.project_root.iterdir()) == root_before


def test_valid_zip_built_by_test_helper_is_accepted(
    target: AppEnvironment, tmp_path: Path, database_bytes: bytes
) -> None:
    # 不正な ZIP のテストが、正しい ZIP との差分だけで拒否されていることの前提
    zip_path = build_zip(tmp_path / "valid.zip", {"studio.sqlite3": database_bytes})

    result = restore(target, zip_path, overwrite=True)

    assert result.database_path.read_bytes() == database_bytes


@pytest.mark.parametrize(
    "name",
    [
        "../studio.sqlite3",
        "..\\studio.sqlite3",
        "/studio.sqlite3",
        "C:/studio.sqlite3",
        "C:studio.sqlite3",
        "//server/share/studio.sqlite3",
        "\\\\server\\share\\studio.sqlite3",
        "studio.sqlite3:stream",
        "CON",
        "NUL.txt",
        "studio.sqlite3 ",
        "studio.sqlite3.",
        "Studio.sqlite3",
        "STUDIO.SQLITE3",
        ".ENV",
        "data/studio.sqlite3",
        "studio.sqlite3-wal",
        "studio.sqlite3.bak-v0",
        "studio.sqlite3.bak-v01",
        "notes.txt",
    ],
)
def test_rejects_entries_outside_allowlist(
    target: AppEnvironment, tmp_path: Path, database_bytes: bytes, name: str
) -> None:
    zip_path = build_zip(tmp_path / "bad.zip", {"studio.sqlite3": database_bytes}, extra=[(name, b"x")])

    assert_rejected(target, zip_path, "想定外のエントリ")


def test_rejects_name_truncated_at_nul(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    # zipfile は名前を NUL で切り捨てるため、切り捨て後に許可リストの名前になるものも拒否する
    zip_path = build_zip(
        tmp_path / "nul.zip", {"studio.sqlite3": database_bytes}, entries=[("studio.sqlite3Xevil", database_bytes)]
    )
    zip_path.write_bytes(zip_path.read_bytes().replace(b"studio.sqlite3Xevil", b"studio.sqlite3\x00evil"))

    assert_rejected(target, zip_path, "想定外のエントリ")


def test_rejects_duplicate_names(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    with pytest.warns(UserWarning, match="Duplicate name"):
        zip_path = build_zip(
            tmp_path / "duplicate.zip", {"studio.sqlite3": database_bytes}, extra=[("studio.sqlite3", b"other")]
        )

    assert_rejected(target, zip_path, "同じ名前のエントリが複数")


@pytest.mark.parametrize(
    ("name", "mode"),
    [
        ("studio.sqlite3", stat.S_IFLNK | 0o777),
        (".env", stat.S_IFLNK | 0o777),
        ("studio.sqlite3", stat.S_IFDIR | 0o755),
        ("studio.sqlite3", stat.S_IFIFO | 0o644),
    ],
)
def test_rejects_non_regular_entries_even_with_allowed_names(
    target: AppEnvironment, tmp_path: Path, database_bytes: bytes, name: str, mode: int
) -> None:
    files = {"studio.sqlite3": database_bytes, ".env": b"VPS_PORT=8501\n"}
    entries: list[ZipEntry] = [(entry_info(key, mode) if key == name else key, value) for key, value in files.items()]
    zip_path = build_zip(tmp_path / "link.zip", files, entries=entries)

    assert_rejected(target, zip_path, "ファイル以外")


def test_rejects_directory_entries(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    zip_path = build_zip(tmp_path / "dir.zip", {"studio.sqlite3": database_bytes}, extra=[(".env/", b"")])

    assert_rejected(target, zip_path, "想定外のエントリ")


def test_regular_entries_without_unix_mode_are_accepted(
    target: AppEnvironment, tmp_path: Path, database_bytes: bytes
) -> None:
    # Windows のツールで作った ZIP は上位 16 ビットが 0（種類の情報なし）のため、通常のファイルとして扱う
    files = {"studio.sqlite3": database_bytes}
    zip_path = build_zip(tmp_path / "dos.zip", files, entries=[(entry_info("studio.sqlite3", 0), database_bytes)])

    assert restore(target, zip_path, overwrite=True).database_path.read_bytes() == database_bytes


def test_rejects_encrypted_entries(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    zip_path = build_zip(tmp_path / "encrypted.zip", {"studio.sqlite3": database_bytes})
    zip_path.write_bytes(patch_central_directory(zip_path.read_bytes(), b"studio.sqlite3", 8, 0x1))

    assert_rejected(target, zip_path, "暗号化")


def test_rejects_unsupported_compression(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    info = zipfile.ZipInfo("studio.sqlite3")
    info.compress_type = zipfile.ZIP_BZIP2
    zip_path = build_zip(tmp_path / "bzip2.zip", {"studio.sqlite3": database_bytes}, entries=[(info, database_bytes)])

    assert_rejected(target, zip_path, "圧縮方式")


def test_entry_count_limit(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    zip_path = build_zip(tmp_path / "many.zip", {"studio.sqlite3": database_bytes})

    assert_rejected(target, zip_path, "ファイルが多すぎます", ArchiveLimits(max_entries=1))
    # 上限ちょうどは受け付ける（manifest.json と studio.sqlite3 の 2 個）
    assert restore(target, zip_path, overwrite=True, limits=ArchiveLimits(max_entries=2)).database_path.is_file()


def test_total_size_limit(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    zip_path = build_zip(tmp_path / "large.zip", {"studio.sqlite3": database_bytes})
    with zipfile.ZipFile(zip_path) as archive:
        total = sum(info.file_size for info in archive.infolist())

    assert_rejected(target, zip_path, "合計サイズが上限", ArchiveLimits(max_total_bytes=total - 1))
    # 上限ちょうどは受け付ける
    restore(target, zip_path, overwrite=True, limits=ArchiveLimits(max_total_bytes=total))
    assert target.config().database_path.read_bytes() == database_bytes


def test_rejects_oversized_manifest(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    zip_path = build_zip(tmp_path / "manifest.zip", {"studio.sqlite3": database_bytes})

    assert_rejected(target, zip_path, "manifest.json が大きすぎます", ArchiveLimits(max_manifest_bytes=10))


@pytest.mark.parametrize(
    ("content", "match"),
    [
        (b"not a zip file", "ZIP ではありません"),
        (b"", "ZIP ではありません"),
    ],
)
def test_rejects_files_that_are_not_zip(target: AppEnvironment, tmp_path: Path, content: bytes, match: str) -> None:
    path = tmp_path / "broken.zip"
    path.write_bytes(content)

    assert_rejected(target, path, match)


def test_rejects_truncated_zip(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    zip_path = build_zip(tmp_path / "truncated.zip", {"studio.sqlite3": database_bytes})
    zip_path.write_bytes(zip_path.read_bytes()[: zip_path.stat().st_size // 2])

    assert_rejected(target, zip_path, "ZIP ではありません")


def test_rejects_corrupted_entry_data(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    info = zipfile.ZipInfo("studio.sqlite3")
    info.compress_type = zipfile.ZIP_STORED
    zip_path = build_zip(
        tmp_path / "corrupted.zip", {"studio.sqlite3": database_bytes}, entries=[(info, database_bytes)]
    )
    data = bytearray(zip_path.read_bytes())
    position = data.index(b"SQLite format 3") + 100
    data[position] ^= 0xFF
    zip_path.write_bytes(bytes(data))

    assert_rejected(target, zip_path, "壊れているか")


def test_rejects_missing_zip(target: AppEnvironment, tmp_path: Path) -> None:
    assert_rejected(target, tmp_path / "missing.zip", "ZIP ファイルが見つかりません")


def test_rejects_zip_without_manifest(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    path = tmp_path / "no-manifest.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("studio.sqlite3", database_bytes)

    assert_rejected(target, path, "manifest.json がありません")


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"app_id": "other-app"}, "別のアプリの ZIP"),
        ({"format_version": FORMAT_VERSION + 1}, "新しい形式"),
        ({"format_version": "1"}, "形式のバージョン"),
        ({"format_version": True}, "形式のバージョン"),
        ({"schema_version": 0}, "スキーマバージョン"),
        ({"schema_version": "11"}, "スキーマバージョン"),
        ({"created_at": None}, "作成日時"),
        ({"git_commit": 123}, "コミット SHA"),
        ({"files": "studio.sqlite3"}, "ファイルの一覧"),
        ({"files": ["studio.sqlite3"]}, "ファイルの一覧"),
        ({"files": [{"name": "../studio.sqlite3", "size": 1, "sha256": "0" * 64}]}, "ファイル名"),
        ({"files": [{"name": "studio.sqlite3", "size": -1, "sha256": "0" * 64}]}, "ファイルのサイズ"),
        ({"files": [{"name": "studio.sqlite3", "size": 1.5, "sha256": "0" * 64}]}, "ファイルのサイズ"),
        ({"files": [{"name": "studio.sqlite3", "size": 1, "sha256": "abc"}]}, "ハッシュ"),
        ({"files": [{"name": "studio.sqlite3", "size": 1, "sha256": "0" * 64}] * 2}, "ファイルの一覧"),
        ({"files": []}, "必須のファイル（studio.sqlite3）"),
    ],
)
def test_rejects_invalid_manifest(
    target: AppEnvironment, tmp_path: Path, database_bytes: bytes, overrides: dict[str, object], match: str
) -> None:
    zip_path = build_zip(tmp_path / "manifest.zip", {"studio.sqlite3": database_bytes}, overrides=overrides)

    assert_rejected(target, zip_path, match)


@pytest.mark.parametrize(("manifest", "match"), [(b"{not json", "manifest.json の内容"), (b"[]", "別のアプリ")])
def test_rejects_unreadable_manifest(
    target: AppEnvironment, tmp_path: Path, database_bytes: bytes, manifest: bytes, match: str
) -> None:
    zip_path = build_zip(tmp_path / "manifest.zip", {"studio.sqlite3": database_bytes}, manifest=manifest)

    assert_rejected(target, zip_path, match)


def test_rejects_listed_file_missing_from_zip(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    files = {"studio.sqlite3": database_bytes, ".env": b"VPS_PORT=8501\n"}
    zip_path = build_zip(tmp_path / "missing.zip", files, entries=[("studio.sqlite3", database_bytes)])

    assert_rejected(target, zip_path, "必須のファイルが ZIP に含まれていません: .env")


def test_rejects_entry_not_listed_in_manifest(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    zip_path = build_zip(
        tmp_path / "unlisted.zip", {"studio.sqlite3": database_bytes}, extra=[(".env", b"VPS_PORT=8501\n")]
    )

    assert_rejected(target, zip_path, "記録されていないファイル")


@pytest.mark.parametrize("delta", [-1, 1])
def test_rejects_size_mismatch(target: AppEnvironment, tmp_path: Path, database_bytes: bytes, delta: int) -> None:
    listed = [
        {
            "name": "studio.sqlite3",
            "size": len(database_bytes) + delta,
            "sha256": hashlib.sha256(database_bytes).hexdigest(),
        }
    ]
    zip_path = build_zip(tmp_path / "size.zip", {"studio.sqlite3": database_bytes}, overrides={"files": listed})

    assert_rejected(target, zip_path, "サイズまたはハッシュ")


def test_rejects_hash_mismatch(target: AppEnvironment, tmp_path: Path, database_bytes: bytes) -> None:
    listed = [{"name": "studio.sqlite3", "size": len(database_bytes), "sha256": "0" * 64}]
    zip_path = build_zip(tmp_path / "hash.zip", {"studio.sqlite3": database_bytes}, overrides={"files": listed})

    assert_rejected(target, zip_path, "サイズまたはハッシュ")


def test_rejects_database_that_is_not_sqlite(target: AppEnvironment, tmp_path: Path) -> None:
    zip_path = build_zip(tmp_path / "not-db.zip", {"studio.sqlite3": b"not a database" * 100})

    assert_rejected(target, zip_path, "ZIP 内の DB を読み取れません")


def test_rejects_database_failing_integrity_check(target: AppEnvironment, tmp_path: Path) -> None:
    path = tmp_path / "inconsistent.sqlite3"
    make_database(path)
    with closing(sqlite3.connect(path, autocommit=True)) as conn:
        conn.execute("PRAGMA journal_mode = DELETE")
        # 索引の定義だけを別の列に書き換え、索引の内容と表が食い違う DB を作る
        conn.execute("PRAGMA writable_schema = ON")
        conn.execute(
            "UPDATE sqlite_schema SET sql = 'CREATE INDEX idx_tracks_quick_hash ON tracks (title)'"
            " WHERE name = 'idx_tracks_quick_hash'"
        )

    zip_path = build_zip(tmp_path / "inconsistent.zip", {"studio.sqlite3": path.read_bytes()})

    assert_rejected(target, zip_path, "整合性の検証に失敗")


def test_rejects_database_version_different_from_manifest(
    target: AppEnvironment, tmp_path: Path, database_bytes: bytes
) -> None:
    zip_path = build_zip(tmp_path / "version.zip", {"studio.sqlite3": database_bytes}, schema_version=1)

    assert_rejected(target, zip_path, "manifest.json の記録と一致しません")


def test_rejects_newer_schema(target: AppEnvironment, tmp_path: Path) -> None:
    db = tmp_path / "newer.sqlite3"
    make_database(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")

    newer = {"studio.sqlite3": db.read_bytes()}

    assert_rejected(target, build_zip(tmp_path / "newer.zip", newer, schema_version=SCHEMA_VERSION + 1), "アプリを更新")
    # manifest の記録が今のスキーマでも、DB 自体のスキーマで判定する
    assert_rejected(target, build_zip(tmp_path / "newer-db.zip", newer), "アプリを更新")


def test_older_schema_is_restored_and_left_to_migration(
    target: AppEnvironment, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "older.sqlite3"
    make_database(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA user_version = 1")

    older = db.read_bytes()

    result = restore(
        target, build_zip(tmp_path / "older.zip", {"studio.sqlite3": older}, schema_version=1), overwrite=True
    )

    assert result.database_path.read_bytes() == older
    assert "次に起動したときに自動で更新されます" in capsys.readouterr().out
