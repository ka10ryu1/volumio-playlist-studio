"""バックアップ・復元のコマンドライン。backup.cmd / restore.cmd（Windows）から呼び出す。

WSL・Linux では次のように実行する。

    uv run python -m volumio_playlist_studio.backup create --output <保存先のフォルダ>
    uv run python -m volumio_playlist_studio.backup restore <ZIP>

`--yes` は確認を省略する（CI・自動テスト用）。データ形式やロックなどの安全の検証は省略しない。
.env を含めるには `--include-env`、既存のデータを置き換えるには `--overwrite` を、それぞれ明示的に指定する。
"""

import argparse
import logging
import os
from pathlib import Path

from volumio_playlist_studio.backup.common import (
    AppEnvironment,
    BackupCancelledError,
    BackupError,
    ask,
    read_git_state,
    say,
)
from volumio_playlist_studio.backup.create import BackupOptions, create_backup
from volumio_playlist_studio.backup.restore import RestoreOptions, restore_backup
from volumio_playlist_studio.config import PROJECT_ROOT
from volumio_playlist_studio.launcher import streamlit_running

logger = logging.getLogger(__name__)

# 利用者が確認で中止したときの終了コード。backup.ps1 / restore.ps1 は失敗として扱わない
CANCELLED_EXIT_CODE = 3


def main(argv: list[str] | None = None) -> int:
    """バックアップまたは復元を実行する。

    Returns:
        終了コード。成功は 0、失敗は 1、利用者が中止した場合は `CANCELLED_EXIT_CODE`。
    """
    args = _parser().parse_args(argv)
    # .env はここでは環境変数に読み込まず、アプリの起動時と同じ優先順位（環境変数 > .env）で都度解決する
    app = AppEnvironment(PROJECT_ROOT, dict(os.environ))
    try:
        if args.command == "create":
            _create(app, args)
        else:
            _restore(app, args)
    except BackupCancelledError as exc:
        say(str(exc))
        return CANCELLED_EXIT_CODE
    except BackupError as exc:
        say(f"エラー: {exc}")
        logger.warning("backup command failed: command=%s", args.command)
        return 1
    except OSError as exc:
        say(f"エラー: ファイルの読み書きに失敗しました（{exc.strerror or type(exc).__name__}）。")
        logger.warning("backup command failed: command=%s error=%s", args.command, type(exc).__name__)
        return 1

    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m volumio_playlist_studio.backup",
        description="PC の引っ越し・復旧用に、利用者のデータを ZIP にバックアップ・復元する",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="バックアップの ZIP を作る")
    create.add_argument("--output", type=Path, required=True, help="ZIP の保存先のフォルダ")
    create.add_argument("--include-env", action="store_true", help=".env（API キーなどの設定）も含める")
    create.add_argument(
        "--include-db-backups", action="store_true", help="マイグレーション前の DB のバックアップ（bak-v*）も含める"
    )
    create.add_argument("--yes", action="store_true", help="確認を省略する（.env は --include-env のときだけ含める）")
    restore = commands.add_parser("restore", help="バックアップの ZIP から復元する")
    restore.add_argument("zip", type=Path, help="復元する ZIP")
    restore.add_argument("--yes", action="store_true", help="確認を省略する（安全の検証は省略しない）")
    restore.add_argument("--overwrite", action="store_true", help="既存のデータを退避して置き換えることを認める")
    return parser


def _create(app: AppEnvironment, args: argparse.Namespace) -> None:
    include_env = bool(args.include_env)
    if not include_env and not args.yes and app.env_path.is_file():
        say(
            ".env には API キーなどの設定が入っています。ZIP は暗号化されないため、含める場合は ZIP の扱いに"
            "注意してください。"
        )
        say("含めない場合は、新しい PC で .env を設定し直します。")
        include_env = ask(".env も ZIP に含めますか？ [y/N] ")

    options = BackupOptions(
        output_dir=args.output, include_env=include_env, include_db_backups=bool(args.include_db_backups)
    )
    create_backup(app, options, git=read_git_state(app.project_root), app_running=streamlit_running)


def _restore(app: AppEnvironment, args: argparse.Namespace) -> None:
    options = RestoreOptions(zip_path=args.zip, yes=bool(args.yes), overwrite=bool(args.overwrite))
    restore_backup(app, options, git=read_git_state(app.project_root), app_running=streamlit_running, confirm=ask)
