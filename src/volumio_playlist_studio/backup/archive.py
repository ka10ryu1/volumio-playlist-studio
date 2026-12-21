"""バックアップの ZIP の形式と、ZIP の作成・検査・取り出し。

ZIP には manifest.json と、許可リスト（`FILE_ENTRIES`）の名前のファイルだけを平らに入れる。
読み取りでは汎用の展開（extractall）を使わず、許可リストと完全に一致する名前の通常のファイルだけを読む。
許可リストにないエントリ、同じ名前の重複、通常のファイル以外（ディレクトリ、シンボリックリンクなど）が
1 つでもあれば ZIP 全体を拒否する。名前の形式（絶対パス、`..`、ドライブ名、予約名など）ごとの判定はせず、
許可リストとの完全一致だけでまとめて拒否する。
"""

import hashlib
import json
import logging
import stat
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO

from volumio_playlist_studio.backup.common import BackupError, sha256_file
from volumio_playlist_studio.config import DATABASE_FILENAME, ENV_FILENAME

logger = logging.getLogger(__name__)

APP_ID = "volumio-playlist-studio"
# ZIP の形式（manifest の項目、許可するエントリ）を変えたら上げる。新しい形式の ZIP は古いアプリでは復元しない
FORMAT_VERSION = 1
MANIFEST_NAME = "manifest.json"
DATABASE_ENTRY = DATABASE_FILENAME
ENV_ENTRY = ENV_FILENAME
# マイグレーション前のバックアップ（storage/database.py の studio.sqlite3.bak-v<N>）として受け付ける版の上限。
# 新しいアプリで作った ZIP も「想定外のエントリ」ではなく、スキーマの確認で理由を示して拒否できるよう、
# 今のスキーマより十分大きい版まで名前を列挙する
_MAX_DB_BACKUP_VERSION = 999
_CHUNK_SIZE = 1024 * 1024
_SHA256_HEX_LENGTH = 64


def db_backup_name(version: int) -> str:
    """マイグレーション前のバックアップのファイル名（storage/database.py と同じ規則）。"""
    return f"{DATABASE_FILENAME}.bak-v{version}"


DB_BACKUP_ENTRIES = frozenset(db_backup_name(version) for version in range(1, _MAX_DB_BACKUP_VERSION + 1))
FILE_ENTRIES = frozenset({DATABASE_ENTRY, ENV_ENTRY}) | DB_BACKUP_ENTRIES


@dataclass(frozen=True)
class ArchiveLimits:
    """ZIP を読むときの上限。"""

    max_entries: int = 64
    max_total_bytes: int = 32 * 1024**3
    max_manifest_bytes: int = 1024**2


@dataclass(frozen=True)
class ArchivedFile:
    """ZIP に入れたファイルと、検証用のサイズとハッシュ。"""

    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Manifest:
    """ZIP の内容の記録。旧 PC のユーザー名・絶対パス・秘密情報は含めない。

    Attributes:
        schema_version: DB のスキーマバージョン（`PRAGMA user_version`）。
        created_at: 作成日時（ISO 8601、UTC）。
        git_commit: バックアップ元のアプリのコミット SHA。分からなければ None。
        files: ZIP に入れたファイル。
    """

    schema_version: int
    created_at: str
    git_commit: str | None
    files: tuple[ArchivedFile, ...]

    @property
    def names(self) -> frozenset[str]:
        """ZIP に入れたファイルの名前。"""
        return frozenset(file.name for file in self.files)

    @property
    def total_size(self) -> int:
        """ZIP に入れたファイルの合計サイズ（展開後）。"""
        return sum(file.size for file in self.files)

    def to_json(self) -> bytes:
        """manifest.json の内容を返す。"""
        data = {
            "app_id": APP_ID,
            "format_version": FORMAT_VERSION,
            "schema_version": self.schema_version,
            "created_at": self.created_at,
            "git_commit": self.git_commit,
            "files": [{"name": file.name, "size": file.size, "sha256": file.sha256} for file in self.files],
        }
        return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")

    @classmethod
    def from_json(cls, data: bytes) -> Manifest:
        """manifest.json を読み、アプリ識別子・形式・項目を検証する。

        Raises:
            BackupError: 別のアプリの ZIP、新しい形式、項目の不足・不正がある場合。
        """
        try:
            raw = json.loads(data.decode("utf-8"))
        except UnicodeDecodeError, json.JSONDecodeError:
            raise _invalid("内容") from None

        if not isinstance(raw, dict) or raw.get("app_id") != APP_ID:
            raise BackupError("Volumio Playlist Studio のバックアップではありません（別のアプリの ZIP です）。")

        format_version = raw.get("format_version")
        if type(format_version) is int and format_version > FORMAT_VERSION:
            raise BackupError("新しい形式のバックアップです。アプリを更新（git pull）してから復元してください。")

        if type(format_version) is not int or format_version != FORMAT_VERSION:
            raise _invalid("形式のバージョン")

        schema_version = raw.get("schema_version")
        if type(schema_version) is not int or schema_version < 1:
            raise _invalid("スキーマバージョン")

        created_at, git_commit = raw.get("created_at"), raw.get("git_commit")
        if not isinstance(created_at, str) or not (git_commit is None or isinstance(git_commit, str)):
            raise _invalid("作成日時またはコミット SHA")

        return cls(schema_version, created_at, git_commit, _parse_files(raw.get("files")))


def _invalid(item: str) -> BackupError:
    return BackupError(f"manifest.json の{item}が不正です（ZIP が壊れています）。")


def _parse_files(raw: object) -> tuple[ArchivedFile, ...]:
    if not isinstance(raw, list):
        raise _invalid("ファイルの一覧")

    files: list[ArchivedFile] = []
    for item in raw:
        if not isinstance(item, dict):
            raise _invalid("ファイルの一覧")

        name, size, sha256 = item.get("name"), item.get("size"), item.get("sha256")
        if not isinstance(name, str) or name not in FILE_ENTRIES:
            raise _invalid("ファイル名")

        if type(size) is not int or size < 0:
            raise _invalid("ファイルのサイズ")

        if not isinstance(sha256, str) or len(sha256) != _SHA256_HEX_LENGTH:
            raise _invalid("ハッシュ")

        files.append(ArchivedFile(name=name, size=size, sha256=sha256))

    names = [file.name for file in files]
    if len(names) != len(set(names)):
        raise _invalid("ファイルの一覧")

    if DATABASE_ENTRY not in names:
        raise BackupError(f"必須のファイル（{DATABASE_ENTRY}）が ZIP に含まれていません。")

    return tuple(files)


def describe_file(name: str, path: Path) -> ArchivedFile:
    """ZIP に入れるファイルのサイズとハッシュを記録する。"""
    return ArchivedFile(name=name, size=path.stat().st_size, sha256=sha256_file(path))


def write_archive(zip_path: Path, manifest: Manifest, sources: Mapping[str, Path]) -> None:
    """ZIP に manifest.json と、manifest に記録したファイルを書く。

    Args:
        zip_path: 作成する ZIP のパス。既にあれば失敗する。
        manifest: ZIP の内容の記録。
        sources: ZIP 内の名前ごとの、元のファイルのパス。
    """
    now = datetime.now()
    timestamp = (now.year, now.month, now.day, now.hour, now.minute, now.second)
    with zipfile.ZipFile(zip_path, "x", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        archive.writestr(_entry_info(MANIFEST_NAME, timestamp), manifest.to_json())
        for file in manifest.files:
            # DB は 2 GiB を超えることがあるため、常に ZIP64 で書く
            info = _entry_info(file.name, timestamp)
            with sources[file.name].open("rb") as src, archive.open(info, "w", force_zip64=True) as dst:
                while chunk := src.read(_CHUNK_SIZE):
                    dst.write(chunk)


def _entry_info(name: str, timestamp: tuple[int, int, int, int, int, int]) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=timestamp)
    info.compress_type = zipfile.ZIP_DEFLATED
    # 通常のファイルとして記録する（読み取り側はこの種類を確かめる）。利用者固有のデータのため所有者だけ読めるようにする
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    return info


def read_manifest(zip_path: Path, limits: ArchiveLimits) -> Manifest:
    """ZIP のエントリと manifest を検査する（ファイルの中身はまだ読まない）。

    Raises:
        BackupError: ZIP として読めない、想定外のエントリがある、manifest がない・不正な場合。
    """
    with _open_archive(zip_path, limits) as (archive, entries):
        info = entries.get(MANIFEST_NAME)
        if info is None:
            raise BackupError(
                f"{MANIFEST_NAME} がありません（Volumio Playlist Studio のバックアップではないか、ZIP が不完全です）。"
            )

        if info.file_size > limits.max_manifest_bytes:
            raise BackupError(f"{MANIFEST_NAME} が大きすぎます（ZIP が壊れています）。")

        with archive.open(info) as file:
            manifest = Manifest.from_json(file.read(limits.max_manifest_bytes + 1))

    _check_listed(manifest, frozenset(entries) - {MANIFEST_NAME})
    return manifest


def extract_files(zip_path: Path, manifest: Manifest, dest_dir: Path | None, limits: ArchiveLimits) -> None:
    """ZIP から manifest に記録したファイルを読み、サイズとハッシュを検証する。

    Args:
        zip_path: ZIP のパス。
        manifest: `read_manifest` で読んだ manifest。
        dest_dir: 取り出す先のフォルダ（ZIP 内と同じ名前で書く）。None なら検証だけ行う。
        limits: 読むときの上限。

    Raises:
        BackupError: ZIP が壊れている、またはサイズ・ハッシュが manifest と一致しない場合。
    """
    with _open_archive(zip_path, limits) as (archive, entries):
        _check_listed(manifest, frozenset(entries) - {MANIFEST_NAME})
        for expected in manifest.files:
            with archive.open(entries[expected.name]) as src:
                if dest_dir is None:
                    _read_verified(src, expected, lambda _chunk: None)
                    continue

                with (dest_dir / expected.name).open("xb") as dst:
                    _read_verified(src, expected, dst.write)


_Entries = dict[str, zipfile.ZipInfo]


@contextmanager
def _open_archive(zip_path: Path, limits: ArchiveLimits) -> Generator[tuple[zipfile.ZipFile, _Entries]]:
    if not zip_path.is_file():
        raise BackupError(f"ZIP ファイルが見つかりません: {zip_path}")

    try:
        with zipfile.ZipFile(zip_path) as archive:
            yield archive, _check_entries(archive.infolist(), limits)
    except zipfile.BadZipFile, zlib.error, EOFError:
        logger.warning("backup archive unreadable: file=%s", zip_path.name)
        raise BackupError("ZIP ファイルが壊れているか、ZIP ではありません。") from None


def _check_entries(infos: list[zipfile.ZipInfo], limits: ArchiveLimits) -> _Entries:
    if len(infos) > limits.max_entries:
        raise BackupError(f"ZIP 内のファイルが多すぎます（{len(infos)} 個）。このアプリのバックアップではありません。")

    duplicates = sorted(name for name, count in Counter(info.filename for info in infos).items() if count > 1)
    if duplicates:
        raise BackupError(f"ZIP 内に同じ名前のエントリが複数あります: {', '.join(map(repr, duplicates))}")

    for info in infos:
        _check_entry(info)

    total = sum(info.file_size for info in infos)
    if total > limits.max_total_bytes:
        raise BackupError("ZIP の展開後の合計サイズが上限を超えています。このアプリのバックアップではありません。")

    return {info.filename: info for info in infos}


def _check_entry(info: zipfile.ZipInfo) -> None:
    allowed = {MANIFEST_NAME} | FILE_ENTRIES
    # orig_filename は NUL 以降の切り捨てなどを行う前の名前。整形で許可リストの名前に変わるものも拒否する
    if info.filename not in allowed or info.orig_filename != info.filename:
        raise BackupError(f"ZIP に想定外のエントリがあります: {info.orig_filename!r}")

    # 上位 16 ビットは Unix のファイルの種類と権限。種類の情報がないもの（Windows のツールで作った ZIP など）は
    # 通常のファイルとして扱う
    file_type = stat.S_IFMT(info.external_attr >> 16)
    if info.is_dir() or file_type not in {0, stat.S_IFREG}:
        raise BackupError(f"ZIP にファイル以外（ディレクトリやリンクなど）のエントリがあります: {info.filename!r}")

    if info.flag_bits & 0x1:
        raise BackupError(f"ZIP に暗号化されたエントリがあります: {info.filename!r}")

    if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
        raise BackupError(f"ZIP に対応していない圧縮方式のエントリがあります: {info.filename!r}")


def _check_listed(manifest: Manifest, present: frozenset[str]) -> None:
    missing = manifest.names - present
    if missing:
        raise BackupError(f"必須のファイルが ZIP に含まれていません: {', '.join(sorted(missing))}")

    unlisted = present - manifest.names
    if unlisted:
        raise BackupError(f"manifest.json に記録されていないファイルが ZIP にあります: {', '.join(sorted(unlisted))}")


def _read_verified(src: IO[bytes], expected: ArchivedFile, write: Callable[[bytes], object]) -> None:
    # 中央ディレクトリの値に頼らず、実際に読む量にも manifest のサイズを上限として適用する
    digest = hashlib.sha256()
    remaining = expected.size + 1
    while remaining > 0 and (chunk := src.read(min(_CHUNK_SIZE, remaining))):
        remaining -= len(chunk)
        digest.update(chunk)
        write(chunk)

    if remaining != 1 or digest.hexdigest() != expected.sha256:
        logger.warning("backup entry mismatch: entry=%s", expected.name)
        raise BackupError(f"ZIP 内の {expected.name} が壊れています（サイズまたはハッシュが記録と一致しません）。")
