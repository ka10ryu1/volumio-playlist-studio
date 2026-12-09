"""アルバム単位のまとまり。

子供向けかどうかはアルバム単位（`album_key`）で判定し、結果を収録曲すべてに適用する。
プレイリストで同じアルバムから選ぶ曲数の上限（issue #66）には、複数枚組を 1 つにまとめた作品の単位
（`album_work_key`）を別に使う。`album_key` は保存済みの判定のキーになっているため変えない。
"""

import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable

from volumio_playlist_studio.models import Track, TrackMetadata

# ディスクの表記（"CD1"、"Disc 02"、"DISC_2"、"disk-1"、"ディスク1" など）。番号は 1〜99（先頭の 0 は可）に限る
_DISC_LABEL = r"(?:cd|dis[ck]|ディスク)[ _.\-]*0*[1-9]\d?"
# 末尾がディスクの表記のフォルダ名。NFKC で正規化してから名前全体と照合し、`base` が表記の前の名前になる。
# 表記の前には区切り（空白・"_"・"-"・"."）か括弧が必要で、"AlbumCD1" や "Abcd1" のように語の一部と
# 区別できないものはまとめない。"CD1 Bonus" のように表記の後に続きのある名前もまとめない
_DISC_SUFFIX = re.compile(
    rf"(?P<base>.*?)(?:[ _.\-]+{_DISC_LABEL}"
    rf"|[ _.\-]*(?:\(\s*{_DISC_LABEL}\s*\)|\[\s*{_DISC_LABEL}\s*\]|【\s*{_DISC_LABEL}\s*】))",
    re.IGNORECASE,
)
_DISC_ONLY = re.compile(_DISC_LABEL, re.IGNORECASE)


def album_key(track: Track) -> str:
    """同じアルバムとみなすためのキー。曲のフォルダ（音楽ライブラリのルートからの相対パス）とアルバムタグの組。

    CD を取り込んだライブラリでは、1 枚のアルバムが 1 つのフォルダに入っていることが多い。ただしフォルダだけでは、
    ライブラリの直下などに複数のアルバムの曲が混在する場合を区別できないため、アルバムタグと組み合わせる。
    DB にだけ保存し、Jev には送らない（ファイルパスを含むため）。
    """
    folder = track.rel_path.rpartition("/")[0]
    return json.dumps([folder, track.album or ""], ensure_ascii=False)


def group_albums(tracks: list[Track]) -> dict[str, list[Track]]:
    """曲をアルバムごとにまとめる。アルバム内の曲はトラック番号順（番号がなければ後ろ）に並べる。"""
    albums: dict[str, list[Track]] = defaultdict(list)
    for track in tracks:
        albums[album_key(track)].append(track)

    return {
        key: sorted(members, key=lambda t: (t.track_number is None, t.track_number or 0, t.rel_path))
        for key, members in sorted(albums.items())
    }


def strip_disc_label(name: str) -> str | None:
    """複数枚組のディスクごとのフォルダ名から、末尾のディスクの表記を除いた名前を返す。

    "CD1"・"(Disc 1)" のように名前全体がディスクの表記の場合は空文字列、"Album CD1"・"Album (Disc 2)"・"Album - CD2"・
    "アルバム ディスク1" のように末尾がディスクの表記の場合は、その前の名前（"Album" など。間の区切りは除く）を返す。
    大文字・小文字と全角・半角は区別せず、返す名前は NFKC で正規化したもの。番号が 1〜99 でない場合、表記の前に
    区切りや括弧がない場合（"AlbumCD1"）、表記の後に続きがある場合（"CD1 Bonus"）は None を返す。
    """
    normalized = _normalized_folder_name(name)
    if _DISC_ONLY.fullmatch(normalized):
        return ""

    match = _DISC_SUFFIX.fullmatch(normalized)
    if match is None:
        return None

    return match.group("base")


def album_work_key(track: TrackMetadata) -> str | None:
    """アルバムの曲数の上限で、1 つの作品とみなすためのキー。アルバムタグがない曲は None（上限の対象外）。

    `album_key` と同じくフォルダとアルバムタグの組だが、ディスクごとのフォルダ（`strip_disc_label`）は
    複数枚組を 1 つの作品にまとめる。"Album/CD1" のように名前全体がディスクの表記のフォルダは 1 つ上の
    フォルダ（"Album"）として、"Album CD1"・"Album (Disc 2)" のように末尾がディスクの表記のフォルダは、
    同じ親フォルダにある表記を除いた名前のフォルダ（"Album"）として扱う。表記のない "Album" と同じ作品に
    できるよう、作品のフォルダ名（ディスクのフォルダでは 1 つ上のフォルダ名）はどの場合も NFKC で正規化し、
    前後の空白を除いて比べる。
    同じアルバム名でも、別のフォルダにあれば別の作品になる。アルバムタグもキーに含めるため、ディスクのフォルダではないものを誤ってまとめても、
    アルバムタグの違う曲どうしは同じ作品にならない。アルバムタグがない曲は、1 つの「不明なアルバム」に
    まとめると無関係な曲どうしが同じ上限を分け合うことになるため、キーを作らない。
    """
    if track.album is None or not track.album.strip():
        return None

    return json.dumps([_work_folder(track.rel_path), track.album], ensure_ascii=False)


def album_work_disc_counts(tracks: Iterable[TrackMetadata]) -> dict[str, int]:
    """作品（`album_work_key`）ごとに、ライブラリにある CD の枚数を求める。アルバムタグがない曲は含めない。

    枚数は「作品の曲が入っているフォルダの数」と「ディスク番号タグの異なる値の数」の多い方とする。

    - CD1・CD2 などのフォルダに分かれている場合は、フォルダの数で数える。ディスク番号タグがない場合や、
      ディスクごとに取り込んで全ディスクが 1 になっている場合も、枚数を少なく数えないため
    - 1 つのフォルダに全ディスクが入っている場合は、ディスク番号タグの値の数で数える
    - 一部のディスクしかない場合は、ある枚数だけを数える（タグの総枚数は使わない）。2 枚組の 1 枚目だけなら 1 枚

    Returns:
        作品のキーと枚数（1 以上）の辞書。
    """
    folders: dict[str, set[str]] = defaultdict(set)
    disc_numbers: dict[str, set[int]] = defaultdict(set)
    for track in tracks:
        key = album_work_key(track)
        if key is None:
            continue

        folders[key].add(track.rel_path.rpartition("/")[0])
        if track.disc_number is not None:
            disc_numbers[key].add(track.disc_number)

    return {key: max(len(paths), len(disc_numbers[key])) for key, paths in folders.items()}


def album_track_limit(per_disc_limit: int, disc_count: int) -> int:
    """1 つの作品から選ぶ曲数の上限を求める。

    CD 1 枚あたりの上限 N に、2 枚目以降の 1 枚ごとに floor(N / 2) を加える（N + (枚数 - 1) × floor(N / 2)）。
    加える分は 1 枚ごとに切り捨ててから足す。例えば N = 3 なら、1 枚・2 枚組・3 枚組で 3・4・5 曲になる。

    Args:
        per_disc_limit: CD 1 枚あたりの上限（N）。
        disc_count: 作品の CD の枚数（`album_work_disc_counts` で求めたもの）。

    Returns:
        作品全体の上限。

    Raises:
        ValueError: N または枚数が 1 未満の場合。
    """
    if per_disc_limit < 1 or disc_count < 1:
        raise ValueError("per_disc_limit and disc_count must be at least 1")

    return per_disc_limit + (disc_count - 1) * (per_disc_limit // 2)


def _work_folder(rel_path: str) -> str:
    """作品のフォルダ。ディスクごとのフォルダに入っている場合は、ディスクの表記を除いたフォルダを返す。

    作品のフォルダの名前（末尾の 1 階層）は、どの場合も `_normalized_folder_name` と同じ規則でそろえる。
    ディスクのフォルダ（「CD2」）の親、末尾の表記を除いた名前、表記のないフォルダを、同じ形で比べるため。
    """
    folder = rel_path.rpartition("/")[0]
    parent, _, name = folder.rpartition("/")
    base = strip_disc_label(name)
    if base == "":
        # 名前全体がディスクの表記なら、1 つ上のフォルダを作品のフォルダとして同じ規則でそろえる
        parent, _, name = parent.rpartition("/")
        base = None

    if not name:
        return parent

    work_name = _normalized_folder_name(name) if base is None else base
    return f"{parent}/{work_name}" if parent else work_name


def _normalized_folder_name(name: str) -> str:
    """フォルダ名を比べるための形。全角・半角の違いと前後の空白を除く。"""
    return unicodedata.normalize("NFKC", name).strip()
