"""バックアップと復元で共有する処理（設定の解決、ロック、Git の状態、ファイル操作の補助）。"""

import hashlib
import io
import itertools
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values
from dotenv.variables import parse_variables

from volumio_playlist_studio.config import ENV_FILENAME, AppConfig, load_app_config

logger = logging.getLogger(__name__)

# データ保存先に置く、バックアップ・復元の相互排他のためのファイル
LOCK_FILENAME = "backup-restore.lock"
ENV_EXAMPLE_FILENAME = ".env.example"
_CHUNK_SIZE = 1024 * 1024
_GIT_TIMEOUT_SEC = 10.0


class BackupError(Exception):
    """バックアップ・復元を中止する。メッセージはそのまま利用者に表示する（日本語）。"""


class BackupCancelledError(BackupError):
    """利用者が確認で中止を選んだ。"""


@dataclass(frozen=True)
class AppEnvironment:
    """バックアップ・復元の対象のアプリ。

    Attributes:
        project_root: アプリのフォルダ（.env と .env.example を置く場所）。
        environ: .env を読み込む前のプロセスの環境変数。.env の値より優先される（アプリの起動時と同じ）。
    """

    project_root: Path
    environ: Mapping[str, str]

    @property
    def env_path(self) -> Path:
        """.env のパス。"""
        return self.project_root / ENV_FILENAME

    @property
    def env_example_path(self) -> Path:
        """.env.example のパス。"""
        return self.project_root / ENV_EXAMPLE_FILENAME

    def config(self, env_text: str | None = None) -> AppConfig:
        """アプリを起動したときに使われる設定を返す。

        Args:
            env_text: .env の内容。省略時は現在の .env を読む（なければ環境変数だけで決める）。
        """
        if env_text is None:
            env_text = self.env_path.read_text(encoding="utf-8-sig") if self.env_path.is_file() else ""

        values = {
            key: value for key, value in _interpolate(parse_env(env_text), self.environ).items() if value is not None
        }
        return load_app_config({**values, **self.environ})


def parse_env(text: str) -> dict[str, str | None]:
    """.env の内容をキーと値に分ける（python-dotenv と同じ解釈。`${...}` は展開しない）。"""
    return dotenv_values(stream=io.StringIO(text), interpolate=False)


def _interpolate(values: Mapping[str, str | None], environ: Mapping[str, str]) -> dict[str, str | None]:
    """.env の値の `${...}` を、アプリの起動時と同じ優先順位で展開する。

    アプリは `load_dotenv(override=False)` で読み込むため、参照先は環境変数を .env の前の行の値より
    優先する。`dotenv_values()` の展開は .env の値を優先する（override=True 固定）ため使わない。
    """
    resolved: dict[str, str | None] = {}
    for key, value in values.items():
        if value is None:
            resolved[key] = None
            continue

        scope: dict[str, str | None] = {**resolved, **environ}
        resolved[key] = "".join(atom.resolve(scope) for atom in parse_variables(value))

    return resolved


@dataclass(frozen=True)
class GitState:
    """アプリのフォルダの Git の状態。

    Attributes:
        commit: HEAD のコミット SHA。Git がない、リポジトリでないなどで分からなければ None。
        dirty: コミットしていない変更（未追跡のファイルを含む）がある。
        unpushed: 上流ブランチに送信していないコミットがある、または上流ブランチが設定されていない。
    """

    commit: str | None
    dirty: bool = False
    unpushed: bool = False


GitRunner = Callable[[list[str], Path], subprocess.CompletedProcess[str]]


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - 引数は固定値のみ。PATH 上の git を使い、なければ「不明」として扱う
        ["git", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_GIT_TIMEOUT_SEC,
        check=False,
    )


def read_git_state(project_root: Path, run: GitRunner = _run_git) -> GitState:
    """アプリのフォルダの Git の状態を読む。読めない場合はコミットを不明として返し、処理は続ける。

    Args:
        project_root: アプリのフォルダ。
        run: git を実行する関数（テストで差し替える）。
    """
    try:
        head = run(["rev-parse", "--verify", "HEAD"], project_root)
        if head.returncode != 0:
            return GitState(commit=None)

        status = run(["status", "--porcelain=v2", "--branch"], project_root)
    except OSError, subprocess.TimeoutExpired:
        return GitState(commit=None)

    commit = head.stdout.strip() or None
    if status.returncode != 0:
        return GitState(commit=commit)

    dirty, unpushed = parse_git_status(status.stdout)
    return GitState(commit=commit, dirty=dirty, unpushed=unpushed)


def parse_git_status(text: str) -> tuple[bool, bool]:
    """`git status --porcelain=v2 --branch` の出力から、未コミットの変更と未送信のコミットの有無を返す。"""
    lines = text.splitlines()
    dirty = any(line and not line.startswith("#") for line in lines)
    has_upstream = any(line.startswith("# branch.upstream ") for line in lines)
    ahead = 0
    for line in lines:
        if line.startswith("# branch.ab "):
            ahead = int(line.split()[2].lstrip("+"))

    return dirty, not has_upstream or ahead > 0


@contextmanager
def exclusive_lock(data_dir: Path) -> Generator[None]:
    """データ保存先のロックファイルで、バックアップ・復元の同時実行を防ぐ。

    Raises:
        BackupError: 別のバックアップ・復元が実行中（ロックファイルがある）の場合。
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    lock = data_dir / LOCK_FILENAME
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        logger.warning("backup lock exists: file=%s", lock.name)
        raise BackupError(
            "別のバックアップまたは復元を実行中です。終わってから再実行してください。"
            f"実行中でない場合（途中でウィンドウを閉じた場合など）は、{lock} を削除してから再実行してください。"
        ) from exc

    os.close(fd)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def sha256_file(path: Path) -> str:
    """ファイルの SHA-256 を 16 進数で返す。"""
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(_CHUNK_SIZE):
            digest.update(chunk)

    return digest.hexdigest()


def check_integrity(conn: sqlite3.Connection, label: str) -> None:
    """`PRAGMA integrity_check` で DB の整合性を検証する。

    Raises:
        BackupError: 問題が見つかった場合。
    """
    rows = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
    if rows != ["ok"]:
        logger.warning("database integrity check failed: problems=%d", len(rows))
        raise BackupError(f"{label}の整合性の検証に失敗しました（DB が壊れています）。")


def ensure_free_space(directory: Path, required: int, place: str) -> None:
    """フォルダのあるドライブに、必要な空き容量があるかを確かめる。

    Args:
        directory: 書き込むフォルダ。
        required: 必要なバイト数。
        place: メッセージに使う場所の説明（「保存先」など）。

    Raises:
        BackupError: 空き容量が足りない場合。
    """
    free = shutil.disk_usage(directory).free
    if free < required:
        raise BackupError(
            f"{place}の空き容量が足りません（必要: {_megabytes(required)} MB、空き: {_megabytes(free)} MB）。"
        )


def _megabytes(size: int) -> str:
    return f"{size / 1024 / 1024:,.1f}"


def unique_path(directory: Path, stem: str, suffix: str = "") -> Path:
    """既存のファイルと重ならないパスを返す。

    `<stem><suffix>` が既にあれば、`<stem>-2<suffix>`、`<stem>-3<suffix>`... の順に空いている名前を使う。
    """
    candidates = itertools.chain([f"{stem}{suffix}"], (f"{stem}-{number}{suffix}" for number in itertools.count(2)))
    return next(directory / name for name in candidates if not (directory / name).exists())


def copy_durably(source: Path, destination: Path) -> None:
    """ファイルをコピーし、ディスクへの書き込みを終えてから戻る。コピー先が既にあれば失敗する。"""
    with source.open("rb") as src, destination.open("xb") as dst:
        shutil.copyfileobj(src, dst, _CHUNK_SIZE)
        dst.flush()
        os.fsync(dst.fileno())


def atomic_write(path: Path, data: bytes) -> None:
    """同じフォルダの一時ファイルに書いてから置き換え、途中で失敗しても元のファイルを壊さない。"""
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())

        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def say(message: str) -> None:
    """利用者向けのメッセージを画面に表示する（ログには残さない）。"""
    sys.stdout.write(message + "\n")
    sys.stdout.flush()


def ask(question: str) -> bool:
    """利用者に y/N で確かめる。入力できない環境では確かめずに False を返す。"""
    if not sys.stdin.isatty():
        return False

    try:
        answer = input(question)
    except EOFError, KeyboardInterrupt:
        return False

    return answer.strip().lower() in {"y", "yes"}
