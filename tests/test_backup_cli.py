"""バックアップ・復元のコマンドライン、Git の状態の読み取り、Windows の入口（backup.cmd / restore.cmd）のテスト。"""

import builtins
import io
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from test_backup import make_database, track_titles

from volumio_playlist_studio.backup import cli
from volumio_playlist_studio.backup.common import GitState, ask, parse_git_status, read_git_state

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def app_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """コマンドラインが対象にするアプリのフォルダ。データの保存先は conftest の VPS_DATA_DIR（tmp_path/app-data）。"""
    root = tmp_path / "app"
    root.mkdir()
    (root / ".env.example").write_bytes((ROOT / ".env.example").read_bytes())
    monkeypatch.setattr(cli, "PROJECT_ROOT", root)
    # 開発者の PC で起動中のアプリを検知しないよう、ポートの確認を差し替える
    monkeypatch.setattr(cli, "streamlit_running", lambda _port: False)
    return root


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "app-data" / "studio.sqlite3"
    make_database(path)
    return path


def answer_interactively(monkeypatch: pytest.MonkeyPatch, answer: str) -> list[str]:
    questions: list[str] = []

    def fake_input(prompt: str = "") -> str:
        questions.append(prompt)
        return answer

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", fake_input)
    return questions


def test_create_and_restore_round_trip(app_root: Path, database: Path, tmp_path: Path) -> None:
    output = tmp_path / "out"
    output.mkdir()

    assert cli.main(["create", "--output", str(output), "--yes"]) == 0

    (zip_path,) = output.glob("*.zip")
    database.unlink()
    assert cli.main(["restore", str(zip_path), "--yes"]) == 0
    assert track_titles(database) == ["架空の曲 1", "架空の曲 2"]
    # 既存のデータがあるときは、--yes だけでは置き換えない
    assert cli.main(["restore", str(zip_path), "--yes"]) == 1
    assert cli.main(["restore", str(zip_path), "--yes", "--overwrite"]) == 0


def test_create_asks_before_including_env(
    app_root: Path, database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (app_root / ".env").write_text("TYPESAFE_API_KEY=ts-secret-value\n", encoding="utf-8")
    output = tmp_path / "out"
    output.mkdir()
    questions = answer_interactively(monkeypatch, "y")

    assert cli.main(["create", "--output", str(output)]) == 0

    assert questions == [".env も ZIP に含めますか？ [y/N] "]
    (zip_path,) = output.glob("*.zip")
    with zipfile.ZipFile(zip_path) as archive:
        assert ".env" in archive.namelist()


def test_create_excludes_env_without_terminal(app_root: Path, database: Path, tmp_path: Path) -> None:
    (app_root / ".env").write_text("TYPESAFE_API_KEY=ts-secret-value\n", encoding="utf-8")
    output = tmp_path / "out"
    output.mkdir()

    assert cli.main(["create", "--output", str(output)]) == 0

    (zip_path,) = output.glob("*.zip")
    with zipfile.ZipFile(zip_path) as archive:
        assert ".env" not in archive.namelist()


def test_create_with_yes_does_not_ask_or_include_env(
    app_root: Path, database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 確認の省略は、秘密情報を含めることへの同意にはしない
    (app_root / ".env").write_text("TYPESAFE_API_KEY=ts-secret-value\n", encoding="utf-8")
    output = tmp_path / "out"
    output.mkdir()
    questions = answer_interactively(monkeypatch, "y")

    assert cli.main(["create", "--output", str(output), "--yes"]) == 0

    assert questions == []
    (zip_path,) = output.glob("*.zip")
    with zipfile.ZipFile(zip_path) as archive:
        assert ".env" not in archive.namelist()


def test_create_includes_env_with_flag(app_root: Path, database: Path, tmp_path: Path) -> None:
    (app_root / ".env").write_text("TYPESAFE_API_KEY=ts-secret-value\n", encoding="utf-8")
    output = tmp_path / "out"
    output.mkdir()

    assert cli.main(["create", "--output", str(output), "--yes", "--include-env", "--include-db-backups"]) == 0

    (zip_path,) = output.glob("*.zip")
    with zipfile.ZipFile(zip_path) as archive:
        assert ".env" in archive.namelist()


def test_restore_cancelled_by_user(
    app_root: Path, database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "out"
    output.mkdir()
    assert cli.main(["create", "--output", str(output), "--yes"]) == 0
    (zip_path,) = output.glob("*.zip")
    before = database.read_bytes()
    answer_interactively(monkeypatch, "n")

    assert cli.main(["restore", str(zip_path)]) == cli.CANCELLED_EXIT_CODE

    assert database.read_bytes() == before
    assert "復元を中止しました" in capsys.readouterr().out


def test_restore_without_terminal_does_not_proceed(
    app_root: Path, database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "out"
    output.mkdir()
    assert cli.main(["create", "--output", str(output), "--yes"]) == 0
    (zip_path,) = output.glob("*.zip")
    database.unlink()
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))

    # 入力できない環境では確かめられないため、--yes がなければ復元しない
    assert cli.main(["restore", str(zip_path)]) == cli.CANCELLED_EXIT_CODE
    assert not database.exists()


def test_errors_are_reported_with_exit_code(app_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["restore", str(tmp_path / "missing.zip"), "--yes"]) == 1

    assert "エラー: ZIP ファイルが見つかりません" in capsys.readouterr().out


def test_file_system_errors_are_reported_without_traceback(
    app_root: Path, database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "out"
    output.mkdir()
    assert cli.main(["create", "--output", str(output), "--yes"]) == 0
    (zip_path,) = output.glob("*.zip")
    # データの保存先にファイルがあり、フォルダを作れない
    blocked = tmp_path / "blocked"
    blocked.write_text("not a folder", encoding="utf-8")
    monkeypatch.setenv("VPS_DATA_DIR", str(blocked / "data"))
    capsys.readouterr()

    assert cli.main(["restore", str(zip_path), "--yes"]) == 1

    assert "エラー: ファイルの読み書きに失敗しました" in capsys.readouterr().out


def test_restore_aborts_while_app_is_running(
    app_root: Path, database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "out"
    output.mkdir()
    assert cli.main(["create", "--output", str(output), "--yes"]) == 0
    (zip_path,) = output.glob("*.zip")
    monkeypatch.setattr(cli, "streamlit_running", lambda _port: True)

    assert cli.main(["restore", str(zip_path), "--yes", "--overwrite"]) == 1


def test_module_is_runnable() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "volumio_playlist_studio.backup", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 0
    assert "create" in result.stdout
    assert "restore" in result.stdout


def test_ask_requires_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))

    assert not ask("question? ")


@pytest.mark.parametrize(("answer", "expected"), [("y", True), ("YES", True), ("", False), ("n", False)])
def test_ask_accepts_yes(monkeypatch: pytest.MonkeyPatch, answer: str, expected: bool) -> None:
    answer_interactively(monkeypatch, answer)

    assert ask("question? ") is expected


def test_ask_treats_interrupt_as_no(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(_prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", interrupted)

    assert not ask("question? ")


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("# branch.oid abc\n# branch.head main\n# branch.upstream origin/main\n# branch.ab +0 -0\n", (False, False)),
        ("# branch.oid abc\n# branch.upstream origin/main\n# branch.ab +2 -0\n", (False, True)),
        ("# branch.oid abc\n# branch.head feature\n", (False, True)),
        (
            "# branch.upstream origin/main\n# branch.ab +0 -3\n1 .M N... 100644 100644 100644 a b src/x.py\n",
            (True, False),
        ),
        ("# branch.upstream origin/main\n# branch.ab +0 -0\n? new_file.py\n", (True, False)),
    ],
)
def test_parse_git_status(status: str, expected: tuple[bool, bool]) -> None:
    assert parse_git_status(status) == expected


def test_read_git_state_reports_commit_and_changes(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def run(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        assert cwd == tmp_path
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(args, 0, stdout="c" * 40 + "\n")

        return subprocess.CompletedProcess(args, 0, stdout="# branch.ab +1 -0\n# branch.upstream o/m\n? x\n")

    assert read_git_state(tmp_path, run) == GitState(commit="c" * 40, dirty=True, unpushed=True)
    assert calls == [["rev-parse", "--verify", "HEAD"], ["status", "--porcelain=v2", "--branch"]]


def test_read_git_state_keeps_commit_when_status_fails(tmp_path: Path) -> None:
    def run(args: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0 if args[0] == "rev-parse" else 128, stdout="d" * 40)

    assert read_git_state(tmp_path, run) == GitState(commit="d" * 40)


@pytest.mark.parametrize("error", [FileNotFoundError(2, "git"), subprocess.TimeoutExpired("git", 10)])
def test_read_git_state_is_unknown_without_git(tmp_path: Path, error: Exception) -> None:
    def run(_args: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
        raise error

    assert read_git_state(tmp_path, run) == GitState(commit=None)


def test_read_git_state_is_unknown_outside_repository(tmp_path: Path) -> None:
    # git が使えるかどうかに関わらず、リポジトリでなければコミットは不明になる
    assert read_git_state(tmp_path).commit is None


@pytest.mark.parametrize(
    ("script_name", "module_args", "flags"),
    [
        (
            "backup.ps1",
            '"-m", "volumio_playlist_studio.backup", "create", "--output", $OutputDir',
            ['"--include-env"', '"--include-db-backups"', '"--yes"'],
        ),
        ("restore.ps1", '"-m", "volumio_playlist_studio.backup", "restore", $ZipPath', ['"--yes"', '"--overwrite"']),
    ],
)
def test_windows_scripts_call_backup_module(script_name: str, module_args: str, flags: list[str]) -> None:
    script = (ROOT / "scripts" / "windows" / script_name).read_text(encoding="utf-8-sig")

    assert 'Join-Path $projectRoot "$venvName\\Scripts\\python.exe"' in script
    assert module_args in script
    for flag in flags:
        assert flag in script

    assert "System.Windows.Forms" in script
    # Python の UTF-8 の出力を、パイプやファイルに出しても化けないように読む
    assert "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8" in script
    # 確認やダイアログで中止したときは失敗として扱わず、何も変更していないことを終了コードで伝える
    assert f"-eq {cli.CANCELLED_EXIT_CODE}) {{ Finish {cli.CANCELLED_EXIT_CODE} }}" in script
    assert script.count(f"Finish {cli.CANCELLED_EXIT_CODE}") == 2
    assert "uv run" not in script


@pytest.mark.parametrize("launcher_name", ["backup.cmd", "restore.cmd"])
def test_windows_launcher_passes_exit_code_without_second_pause(launcher_name: str) -> None:
    text = (ROOT / launcher_name).read_text(encoding="ascii")

    # 中止（終了コード 3）を失敗と区別できるよう、.ps1 の終了コードをそのまま返す
    assert text.rstrip().splitlines()[-1] == "exit /b %errorlevel%"
    # Enter キーの待機は .ps1 の 1 回だけにする（失敗時に 2 回待たせない）
    assert not [line for line in text.splitlines() if line.strip().lower() == "pause"]
