"""復元時の .env の扱い（未作成・未編集の雛形への取り込み、編集済みの .env の維持と .env.restored への退避）のテスト。

値は架空のもの。画面に表示するのはキー名だけで、値を出さないことも確かめる。
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from test_backup import backup, make_app, make_database, restore

from volumio_playlist_studio import config
from volumio_playlist_studio.backup.common import AppEnvironment, BackupError, atomic_write, parse_env
from volumio_playlist_studio.backup.env_file import EnvAction, plan_env_restore, report_env_plan

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = (ROOT / ".env.example").read_bytes()
OLD_ENV = (
    "TYPESAFE_API_KEY=ts-old-secret\n"
    "VOLUMIO_HOST=volumio.example\n"
    "VPS_LAN=1\n"
    "VPS_PORT=8600\n"
    "VPS_DATA_DIR=C:/Users/old-user/vps-data\n"
    "VPS_LAN_ADDRESS=192.0.2.10\n"
    "MY_CUSTOM_SETTING=custom-secret\n"
)
SECRETS = ("ts-old-secret", "custom-secret", "old-user", "192.0.2.10")


@pytest.fixture
def old_zip(tmp_path: Path) -> Path:
    app = make_app(tmp_path, "old-pc")
    make_database(app.config().database_path)
    app.env_path.write_text(OLD_ENV, encoding="utf-8")
    return backup(app, tmp_path / "out", include_env=True)


def assert_no_secrets(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text


@pytest.mark.parametrize("current", [None, EXAMPLE], ids=["missing", "template"])
def test_imports_selected_keys_into_template(
    tmp_path: Path, old_zip: Path, current: bytes | None, capsys: pytest.CaptureFixture[str]
) -> None:
    app = make_app(tmp_path, "new-pc")
    if current is not None:
        app.env_path.write_bytes(current)

    result = restore(app, old_zip, yes=True)

    values = parse_env(app.env_path.read_text(encoding="utf-8"))
    assert values["TYPESAFE_API_KEY"] == "ts-old-secret"
    assert values["VOLUMIO_HOST"] == "volumio.example"
    assert values["VPS_LAN"] == "1"
    assert values["VPS_PORT"] == "8600"
    # PC ごとに決まる設定は新しい PC の値（.env.example の既定値）のまま
    assert values["VPS_DATA_DIR"] == ""
    assert "VPS_LAN_ADDRESS" not in values
    assert "MY_CUSTOM_SETTING" not in values
    # 取り込んだキーの行以外（コメントなど）は .env.example のまま残す
    imported = ("TYPESAFE_API_KEY=", "VOLUMIO_HOST=", "VPS_LAN=", "VPS_PORT=")
    env_lines = app.env_path.read_text(encoding="utf-8").splitlines()
    example_lines = EXAMPLE.decode("utf-8").splitlines()
    assert len(env_lines) == len(example_lines)
    assert [line for line in env_lines if not line.startswith(imported)] == [
        line for line in example_lines if not line.startswith(imported)
    ]
    # .env.example にないキーの値を手で移せるよう、ZIP 内の .env を残す
    assert result.restored_env_path == app.project_root / ".env.restored"
    assert result.restored_env_path.read_text(encoding="utf-8") == OLD_ENV
    out = capsys.readouterr().out
    assert "TYPESAFE_API_KEY, VOLUMIO_HOST, VPS_LAN, VPS_PORT" in out
    assert "この PC の値を使う設定（取り込んでいません）: VPS_DATA_DIR, VPS_LAN_ADDRESS" in out
    assert ".env.example にない設定（取り込んでいません）: MY_CUSTOM_SETTING" in out
    assert "VOLUMIO_HOST, VPS_LAN は、この PC でも同じ値で使えるか確認してください" in out
    assert_no_secrets(out)


def test_restored_location_ignores_old_data_dir(tmp_path: Path, old_zip: Path) -> None:
    # 旧 PC の VPS_DATA_DIR を有効にして、別の場所に空の正本を作らない
    app = make_app(tmp_path, "new-pc")

    result = restore(app, old_zip, yes=True)

    assert result.database_path == app.config().database_path
    assert result.database_path == app.project_root / "data" / "studio.sqlite3"


def test_keeps_edited_env_and_sets_archived_env_aside(
    tmp_path: Path, old_zip: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app = make_app(tmp_path, "new-pc")
    edited = "TYPESAFE_API_KEY=ts-new-pc\nVPS_PORT=8600\n"
    app.env_path.write_text(edited, encoding="utf-8")

    result = restore(app, old_zip, yes=True)

    assert app.env_path.read_text(encoding="utf-8") == edited
    assert result.restored_env_path == app.project_root / ".env.restored"
    assert result.restored_env_path.read_text(encoding="utf-8") == OLD_ENV
    out = capsys.readouterr().out
    assert "編集済みのため変更していません" in out
    assert (
        "値が異なる設定: MY_CUSTOM_SETTING, TYPESAFE_API_KEY, VOLUMIO_HOST, VPS_DATA_DIR, VPS_LAN, VPS_LAN_ADDRESS"
        in out
    )
    assert "ts-new-pc" not in out
    assert_no_secrets(out)


def test_does_not_overwrite_existing_restored_env(tmp_path: Path, old_zip: Path) -> None:
    app = make_app(tmp_path, "new-pc")
    app.env_path.write_text("VPS_PORT=8600\n", encoding="utf-8")
    (app.project_root / ".env.restored").write_text("previous\n", encoding="utf-8")

    first = restore(app, old_zip, yes=True, overwrite=True).restored_env_path
    second = restore(app, old_zip, yes=True, overwrite=True).restored_env_path

    assert first == app.project_root / ".env.restored-2"
    assert second == app.project_root / ".env.restored-3"
    assert first.read_text(encoding="utf-8") == OLD_ENV
    assert (app.project_root / ".env.restored").read_text(encoding="utf-8") == "previous\n"


@pytest.mark.parametrize("current", [None, "VPS_PORT=8600\n"], ids=["missing", "edited"])
def test_keeps_new_pc_settings_when_zip_has_no_env(
    tmp_path: Path, current: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    old_app = make_app(tmp_path, "old-pc")
    make_database(old_app.config().database_path)
    zip_path = backup(old_app, tmp_path / "out")
    app = make_app(tmp_path, "new-pc")
    if current is not None:
        app.env_path.write_text(current, encoding="utf-8")

    result = restore(app, zip_path, yes=True)

    assert result.restored_env_path is None
    assert (app.env_path.read_text(encoding="utf-8") if app.env_path.exists() else None) == current
    assert not (app.project_root / ".env.restored").exists()
    assert "ZIP に .env は含まれていません" in capsys.readouterr().out


def test_reports_keys_overridden_by_environment(
    tmp_path: Path, old_zip: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app = make_app(tmp_path, "new-pc", VPS_PORT="8700")

    restore(app, old_zip, yes=True)

    # .env には取り込むが、アプリの起動時には環境変数が優先される
    assert parse_env(app.env_path.read_text(encoding="utf-8"))["VPS_PORT"] == "8600"
    assert app.config().port == 8700
    assert "環境変数の値が使われる設定: VPS_PORT" in capsys.readouterr().out


def test_template_without_extra_keys_leaves_no_restored_env(tmp_path: Path) -> None:
    old_app = make_app(tmp_path, "old-pc")
    make_database(old_app.config().database_path)
    old_app.env_path.write_text("TYPESAFE_API_KEY=ts-old-secret\nVPS_DATA_DIR=C:/old\n", encoding="utf-8")
    zip_path = backup(old_app, tmp_path / "out", include_env=True)
    app = make_app(tmp_path, "new-pc")

    result = restore(app, zip_path, yes=True)

    # 取り込めなかった値がなければ、秘密情報を含むファイルを余分に残さない
    assert result.restored_env_path is None
    assert parse_env(app.env_path.read_text(encoding="utf-8"))["TYPESAFE_API_KEY"] == "ts-old-secret"


def test_plan_keeps_line_endings_of_example() -> None:
    example = b"# comment\r\nTYPESAFE_API_KEY=\r\nVPS_PORT=8501\r\n"

    plan = plan_env_restore(None, example, b"TYPESAFE_API_KEY=ts-key\n", set())

    assert plan.new_env == b"# comment\r\nTYPESAFE_API_KEY=ts-key\r\nVPS_PORT=8501\r\n"
    assert plan.imported == ("TYPESAFE_API_KEY",)


def test_plan_does_not_import_values_needing_quotes() -> None:
    archived = b"VOLUMIO_HOST='volumio local'\nVPS_PORT=8600\nTYPESAFE_API_KEY=a#b\n"

    plan = plan_env_restore(EXAMPLE, EXAMPLE, archived, set())

    assert plan.action is EnvAction.MERGED
    assert plan.imported == ("VPS_PORT",)
    assert plan.unsupported == ("TYPESAFE_API_KEY", "VOLUMIO_HOST")
    assert plan.restored == archived
    assert plan.new_env is not None
    values = parse_env(plan.new_env.decode("utf-8"))
    assert values["VOLUMIO_HOST"] == ""
    assert values["TYPESAFE_API_KEY"] == ""


def test_plan_treats_key_missing_from_example_as_unknown() -> None:
    example = b"VPS_PORT=8501\n"

    plan = plan_env_restore(None, example, b"TYPESAFE_API_KEY=ts-key\nVPS_PORT=8600\n", set())

    assert plan.imported == ("VPS_PORT",)
    assert plan.unknown == ("TYPESAFE_API_KEY",)
    assert plan.new_env == b"VPS_PORT=8600\n"


def test_plan_requires_example_for_import() -> None:
    with pytest.raises(BackupError, match=r"\.env\.example が見つかりません"):
        plan_env_restore(None, None, b"VPS_PORT=8600\n", set())


def test_plan_rejects_env_that_is_not_utf8() -> None:
    with pytest.raises(BackupError, match=r"ZIP 内の \.env を読み取れません"):
        plan_env_restore(None, EXAMPLE, "VOLUMIO_HOST=ボリューミオ\n".encode("cp932"), set())


def test_missing_example_aborts_before_changing_data(tmp_path: Path, old_zip: Path) -> None:
    app = make_app(tmp_path, "new-pc")
    make_database(app.config().database_path, titles=("新しい PC の架空の曲",))
    before = app.config().database_path.read_bytes()
    app.env_example_path.unlink()

    with pytest.raises(BackupError, match=r"\.env\.example が見つかりません"):
        restore(app, old_zip, overwrite=True)

    assert app.config().database_path.read_bytes() == before
    assert not app.env_path.exists()


def test_env_files_from_restore_are_ignored_by_git() -> None:
    git = shutil.which("git")
    assert git is not None, "git が必要です"

    def ignored(name: str) -> bool:
        result = subprocess.run(  # noqa: S603 - 引数は固定値のみ
            [git, "check-ignore", "--quiet", "--no-index", name], cwd=ROOT, check=False
        )
        return result.returncode == 0

    for name in (
        ".env",
        ".env.restored",
        ".env.restored-2",
        ".env.restored-12",
        ".env.x1y2.tmp",
        ".env.restored.abc.tmp",
    ):
        assert ignored(name), name

    assert not ignored(".env.example")
    # 復元先のデータの保存先に作る一時ファイル・退避フォルダ（既定の data 以下）も管理しない
    for name in ("data/studio.sqlite3-restore.tmp", "data/before-restore-20260101-000000/studio.sqlite3"):
        assert ignored(name), name


def test_app_environment_reads_env_with_bom(tmp_path: Path) -> None:
    app: AppEnvironment = make_app(tmp_path, "app", VPS_DATA_DIR="")
    custom = tmp_path / "custom"
    app.env_path.write_bytes(b"\xef\xbb\xbf" + f"VPS_DATA_DIR={custom}\n".encode())

    # 環境変数が空でも設定されていれば .env より優先される（アプリの起動時と同じ）
    assert app.config().data_dir != custom
    assert AppEnvironment(app.project_root, {}).config().data_dir == custom


def test_app_environment_interpolates_like_application_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app: AppEnvironment = make_app(tmp_path, "app")
    old_base = tmp_path / "old"
    actual_base = tmp_path / "actual"
    app.env_path.write_text(f"BASE={old_base}\nVPS_DATA_DIR=${{BASE}}/data\n", encoding="utf-8")
    environ = {"BASE": str(actual_base)}

    # .env の中で参照する変数が環境変数にもあれば、アプリの起動時（load_dotenv(override=False)）と同じく環境変数を使う
    assert AppEnvironment(app.project_root, environ).config().data_dir == actual_base / "data"

    # 実際のアプリの起動処理で読み込んだ結果とも一致する
    # load_dotenv が書き込む環境変数も、テストの後に元に戻るよう monkeypatch に記録させる
    for key in [key for key in os.environ if key.startswith("VPS_")] + [config.DATA_DIR_ENV]:
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("BASE", str(actual_base))
    config.load_env_file(app.env_path)
    assert config.load_app_config().data_dir == actual_base / "data"

    # 環境変数になければ、.env の前の行の値で展開する
    assert AppEnvironment(app.project_root, {}).config().data_dir == old_base / "data"


def test_reports_values_that_cannot_be_imported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old_app = make_app(tmp_path, "old-pc")
    make_database(old_app.config().database_path)
    old_app.env_path.write_text("VOLUMIO_HOST='volumio local'\n", encoding="utf-8")
    zip_path = backup(old_app, tmp_path / "out", include_env=True)
    app = make_app(tmp_path, "new-pc")

    result = restore(app, zip_path, yes=True)

    assert result.restored_env_path is not None
    out = capsys.readouterr().out
    assert "値に引用符などを含むため取り込めなかった設定: VOLUMIO_HOST" in out
    assert "volumio local" not in out


def test_atomic_write_keeps_original_on_failure(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()

    # 置き換え先がフォルダで置き換えに失敗しても、一時ファイルを残さない
    with pytest.raises(OSError, match="directory"):
        atomic_write(target, b"new")

    assert target.is_dir()
    assert list(tmp_path.iterdir()) == [target]


def test_env_edited_during_restore_is_not_overwritten(
    tmp_path: Path, old_zip: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 計画の時点では未作成でも、確認の入力待ちの間に作られた .env は上書きしない
    app = make_app(tmp_path, "new-pc")
    edited = "TYPESAFE_API_KEY=ts-typed-meanwhile\n"

    def edit_while_waiting(_question: str) -> bool:
        app.env_path.write_text(edited, encoding="utf-8")
        return True

    result = restore(app, old_zip, confirm=edit_while_waiting)

    assert app.env_path.read_text(encoding="utf-8") == edited
    assert result.restored_env_path == app.project_root / ".env.restored"
    assert result.restored_env_path.read_text(encoding="utf-8") == OLD_ENV
    out = capsys.readouterr().out
    assert "復元の途中で作成・変更されたため" in out
    assert "ts-typed-meanwhile" not in out
    assert_no_secrets(out)


@pytest.mark.parametrize("current", [None, b"VPS_PORT=8600\n"], ids=["merge", "set-aside"])
def test_lines_without_assignment_are_not_shown(current: bytes | None, capsys: pytest.CaptureFixture[str]) -> None:
    # API キーだけを貼った行などは python-dotenv がキーとして返すが、名前として表示しない
    archived = b"ts-pasted-secret-key\nsk_live_identifier_like_secret\nts-pasted=secret-tail\nMY_SETTING=value\n"

    plan = plan_env_restore(current, EXAMPLE, archived, set())

    assert plan.uninterpretable == 3
    assert plan.restored == archived
    assert "ts-pasted-secret-key" not in (*plan.unknown, *plan.differing)
    assert "sk_live_identifier_like_secret" not in (*plan.unknown, *plan.differing)
    assert "ts-pasted" not in (*plan.unknown, *plan.differing)
    assert "MY_SETTING" in (*plan.unknown, *plan.differing)
    report_env_plan(plan, Path(".env.restored"))
    out = capsys.readouterr().out
    assert "設定として解釈できない行が 3 行" in out
    assert "ts-pasted-secret-key" not in out
    assert "sk_live_identifier_like_secret" not in out
    assert "ts-pasted" not in out


def test_uninterpretable_lines_keep_archived_env(tmp_path: Path) -> None:
    plan = plan_env_restore(None, EXAMPLE, b"VPS_PORT=8600\nstray-line\n", set())

    # 値を手で移せるよう、解釈できない行だけでも ZIP 内の .env を残す
    assert plan.unknown == ()
    assert plan.restored is not None
