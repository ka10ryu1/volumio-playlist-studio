"""復元時の .env の扱い（ZIP 内の .env からの取り込み、または .env.restored への退避）。

setup.cmd が .env.example をコピーするため、.env があることだけでは設定済みと判断しない。
.env がない、または .env.example と完全に一致する未編集の雛形なら、ZIP 内の .env から決まったキーの値だけを
取り込む。編集済みなら変更せず、ZIP 内の .env を .env.restored として残す。値は画面にもログにも出さない。
"""

import logging
import re
from collections.abc import Container
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from volumio_playlist_studio.backup.common import BackupError, atomic_write, parse_env, say, unique_path
from volumio_playlist_studio.config import (
    DATA_DIR_ENV,
    ENV_FILENAME,
    LAN_ADDRESS_ENV,
    LAN_ENV,
    PORT_ENV,
    TYPESAFE_API_KEY_ENV,
    VOLUMIO_HOST_ENV,
)

logger = logging.getLogger(__name__)

# 旧 PC の値を引き継ぐキー
IMPORTED_KEYS = (TYPESAFE_API_KEY_ENV, VOLUMIO_HOST_ENV, LAN_ENV, PORT_ENV)
# PC ごとに決まるため、取り込まずに新しい PC の値（既定値）を使うキー
LOCAL_KEYS = (DATA_DIR_ENV, LAN_ADDRESS_ENV)
# 同じ値で使えるとは限らないため、復元後に確かめてもらうキー
RECHECK_KEYS = (VOLUMIO_HOST_ENV, LAN_ENV)
RESTORED_ENV_STEM = ".env.restored"
# 引用符やエスケープが要らない値だけを自動で書き込む。それ以外は .env.restored から手で移してもらう
_PLAIN_VALUE = re.compile(r"[^\s'\"#\\$]*")
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=.*")
# 画面にキー名として表示してよい名前。`=` のない行（API キーだけを貼った行など）は、python-dotenv が行全体を
# キーとして返すため、名前の形と値の有無で区別し、内容を表示しない
_KEY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class EnvAction(StrEnum):
    """.env の扱い。"""

    NOT_IN_ARCHIVE = "not_in_archive"  # ZIP に .env がない。この PC の設定を維持する
    MERGED = "merged"  # 未作成・未編集の雛形の .env に、ZIP 内の値を取り込む
    SET_ASIDE = "set_aside"  # 編集済みの .env は変更せず、ZIP 内の .env を .env.restored に残す


@dataclass(frozen=True)
class EnvPlan:
    """復元時に .env をどう扱うか。キー名だけを持ち、利用者への表示にもキー名だけを使う。

    Attributes:
        action: .env の扱い。
        new_env: .env に書く内容（`MERGED` のとき）。
        restored: .env.restored に書く内容（ZIP 内の .env そのもの）。残す必要がなければ None。
        imported: .env に取り込んだキー。
        local: ZIP にあったが、取り込まずにこの PC の値を使うキー。
        unknown: .env.example にないため取り込まなかったキー。
        unsupported: 値に引用符などが含まれ、自動で書き込めなかったキー。
        differing: 編集済みの .env と ZIP 内の .env で値が異なるキー（`SET_ASIDE` のとき）。
        overridden: 環境変数が設定されているため、.env の値が使われないキー。
        uninterpretable: ZIP 内の .env のうち、設定として解釈できない行の数（内容は表示しない）。
        current: 計画を決めたときのこの PC の .env の内容。書き込む直前に変わっていないかを確かめる。
        archived: ZIP 内の .env の内容。
        changed_during_restore: 計画の後に .env が作成・変更されたため、書き込まずに退避に切り替えた。
    """

    action: EnvAction
    new_env: bytes | None = None
    restored: bytes | None = None
    imported: tuple[str, ...] = ()
    local: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()
    unsupported: tuple[str, ...] = ()
    differing: tuple[str, ...] = ()
    overridden: tuple[str, ...] = ()
    uninterpretable: int = 0
    current: bytes | None = None
    archived: bytes | None = None
    changed_during_restore: bool = False


def plan_env_restore(
    current: bytes | None, example: bytes | None, archived: bytes | None, environ: Container[str]
) -> EnvPlan:
    """ZIP 内の .env をどう扱うかを決める（ファイルはまだ変更しない）。

    Args:
        current: この PC の .env の内容。なければ None。
        example: この PC の .env.example の内容。なければ None。
        archived: ZIP 内の .env の内容。ZIP に .env がなければ None。
        environ: 設定されている環境変数の名前（.env の値より優先される）。

    Raises:
        BackupError: 取り込みに必要な .env.example がない、または ZIP 内の .env を読めない場合。
    """
    if archived is None:
        return EnvPlan(EnvAction.NOT_IN_ARCHIVE)

    if current is not None and current != example:
        return _plan_set_aside(current, archived)

    if example is None:
        raise BackupError(".env.example が見つかりません。アプリのファイルが揃っているか確認してください。")

    return _plan_merge(example, archived, current, environ)


def _plan_set_aside(current: bytes | None, archived: bytes, *, changed: bool = False) -> EnvPlan:
    archived_values, uninterpretable = _parse(archived, "ZIP 内の .env")
    current_values = {} if current is None else _parse(current, "この PC の .env")[0]
    differing = sorted(
        key
        for key in current_values.keys() | archived_values.keys()
        if current_values.get(key) != archived_values.get(key)
    )
    return EnvPlan(
        EnvAction.SET_ASIDE,
        restored=archived,
        differing=tuple(differing),
        uninterpretable=uninterpretable,
        current=current,
        archived=archived,
        changed_during_restore=changed,
    )


def _plan_merge(example: bytes, archived: bytes, current: bytes | None, environ: Container[str]) -> EnvPlan:
    values, uninterpretable = _parse(archived, "ZIP 内の .env")
    example_text = _decode(example, ".env.example")
    importable = {
        key: value for key in IMPORTED_KEYS if (value := values.get(key)) is not None and _PLAIN_VALUE.fullmatch(value)
    }
    lines: list[str] = []
    imported: list[str] = []
    for line in example_text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        match = _ASSIGNMENT.fullmatch(body)
        if match is not None and match[1] in importable and match[1] not in imported:
            key = match[1]
            line = f"{key}={importable[key]}{line[len(body) :]}"
            imported.append(key)

        lines.append(line)

    unsupported = sorted(key for key in IMPORTED_KEYS if values.get(key) is not None and key not in importable)
    local = sorted(key for key in LOCAL_KEYS if key in values)
    known = set(parse_env(example_text)) | set(LOCAL_KEYS)
    unknown = sorted(key for key in values if key not in known)
    keep_archived = bool(unknown or unsupported or uninterpretable)
    return EnvPlan(
        EnvAction.MERGED,
        new_env="".join(lines).encode("utf-8"),
        restored=archived if keep_archived else None,
        imported=tuple(key for key in IMPORTED_KEYS if key in imported),
        local=tuple(local),
        unknown=tuple(unknown),
        unsupported=tuple(unsupported),
        overridden=tuple(key for key in IMPORTED_KEYS if key in imported and key in environ),
        uninterpretable=uninterpretable,
        current=current,
        archived=archived,
    )


def _decode(data: bytes, label: str) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BackupError(f"{label} を読み取れません（UTF-8 ではありません）。") from None


def _parse(data: bytes, label: str) -> tuple[dict[str, str], int]:
    """名前の形で値のある設定と、設定として解釈できない行の数を返す。"""
    values = parse_env(_decode(data, label))
    named = {key: value for key, value in values.items() if value is not None and _KEY_NAME.fullmatch(key)}
    return named, len(values) - len(named)


def apply_env_plan(plan: EnvPlan, project_root: Path) -> tuple[EnvPlan, Path | None]:
    """決めた内容で .env と .env.restored を書く。

    計画を決めた後（確認の入力待ちや DB のコピーの間）に .env が作成・変更されていたら、.env は上書きせず、
    ZIP 内の .env を .env.restored に残す扱いに切り替える。

    Returns:
        実際に適用した扱いと、ZIP 内の .env を残したファイルのパス（残さなかった場合は None）。
    """
    env_path = project_root / ENV_FILENAME
    now = env_path.read_bytes() if env_path.is_file() else None
    if plan.new_env is not None and plan.archived is not None and now != plan.current:
        logger.warning("env file changed during restore: action=set_aside")
        plan = _plan_set_aside(now, plan.archived, changed=True)

    restored_path = None
    if plan.restored is not None:
        # 既存の .env.restored は上書きしない（以前の復元で残したものの可能性がある）
        restored_path = unique_path(project_root, RESTORED_ENV_STEM)
        atomic_write(restored_path, plan.restored)

    if plan.new_env is not None:
        atomic_write(env_path, plan.new_env)

    return plan, restored_path


def report_env_plan(plan: EnvPlan, restored_path: Path | None) -> None:
    """.env の扱いを利用者に伝える。値は表示せず、キー名だけを表示する。"""
    if plan.action is EnvAction.NOT_IN_ARCHIVE:
        say(
            "ZIP に .env は含まれていません。この PC の .env の設定をそのまま使います"
            "（Jev を使う場合は .env の TYPESAFE_API_KEY を設定してください）。"
        )
        return

    if plan.action is EnvAction.SET_ASIDE:
        if plan.changed_during_restore:
            say("この PC の .env が復元の途中で作成・変更されたため、.env は変更していません。")
        else:
            say("この PC の .env は編集済みのため変更していません。")

        if plan.differing:
            say(f"  ZIP 内の .env と値が異なる設定: {', '.join(plan.differing)}")

        say("  必要な設定は、手で .env に反映してください。")
    else:
        _report_merge(plan)

    if plan.uninterpretable:
        say(f"  ZIP 内の .env に、設定として解釈できない行が {plan.uninterpretable} 行あります（内容は表示しません）。")

    if restored_path is not None:
        say(
            f"ZIP 内の .env を {restored_path.name} として残しました。API キーなどを含むため、"
            "必要な設定を移したら削除してください。"
        )


def _report_merge(plan: EnvPlan) -> None:
    say(f".env に ZIP 内の設定を取り込みました: {', '.join(plan.imported) or 'なし'}")
    if plan.local:
        say(f"  この PC の値を使う設定（取り込んでいません）: {', '.join(plan.local)}")

    if plan.unknown:
        say(f"  .env.example にない設定（取り込んでいません）: {', '.join(plan.unknown)}")

    if plan.unsupported:
        say(f"  値に引用符などを含むため取り込めなかった設定: {', '.join(plan.unsupported)}")

    if plan.overridden:
        say(f"  環境変数が設定されているため、.env より環境変数の値が使われる設定: {', '.join(plan.overridden)}")

    recheck = [key for key in RECHECK_KEYS if key in plan.imported]
    if recheck:
        say(f"  {', '.join(recheck)} は、この PC でも同じ値で使えるか確認してください。")
