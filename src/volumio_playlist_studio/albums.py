"""アルバム単位のまとまり。

子供向けかどうかはアルバム単位（`album_key`）で判定し、結果を収録曲すべてに適用する。
プレイリストで同じアルバムから選ぶ曲数の上限（issue #66）には、複数枚組を 1 つにまとめた作品の単位
（`album_work_key`）を別に使う。`album_key` は保存済みの判定のキーになっているため変えない。
作品のキーと枚数は保存せず、選曲のたびに曲のパスとタグから求める。
"""

import json
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from volumio_playlist_studio.models import Track, TrackMetadata

# ディスクの表記（"CD1"、"Disc 02"、"DISC_2"、"disk-1"、"ディスク1" など）。番号は 1〜99（先頭の 0 は可）に限る
_DISC_PREFIX = r"(?:cd|dis[ck]|ディスク)[ _.\-]*0*"
_DISC_LABEL = rf"{_DISC_PREFIX}[1-9]\d?"
# ディスクの表記から番号を取り出す
_DISC_NUMBER = re.compile(rf"{_DISC_PREFIX}([1-9]\d?)", re.IGNORECASE)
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
    アルバムタグも、フォルダ名と同じ規則で末尾のディスクの表記を除き（"Album (Disc 1)" → "Album"）、NFKC で
    正規化して比べる（`_work_album`）。
    """
    if track.album is None or not track.album.strip():
        return None

    return json.dumps([_work_folder(track.rel_path), _work_album(track.album)], ensure_ascii=False)


def album_work_disc_counts(tracks: Iterable[TrackMetadata]) -> dict[str, int]:
    """作品（`album_work_key`）ごとに、ライブラリにある CD の枚数を求める。アルバムタグがない曲は含めない。

    枚数は「作品の曲が入っているフォルダの数」「ディスク番号タグの異なる値の数」「アルバムタグの末尾のディスクの表記が
    示す番号の異なる値の数」の最も多いものとする。

    - CD1・CD2 などのフォルダに分かれている場合は、フォルダの数で数える。ディスク番号タグがない場合や、
      ディスクごとに取り込んで全ディスクが 1 になっている場合も、枚数を少なく数えないため
    - 1 つのフォルダに全ディスクが入っている場合は、ディスク番号タグの値の数で数える。ディスク番号タグがなく、
      アルバムタグの末尾のディスクの表記（"Album (Disc 1)"・"Album (Disc 2)"）で分かれている場合は、表記が示す番号の
      数で数える。表記のないタグは 1 枚目とみなす（"Album" と "Album [CD2]" は 2 枚）。同じディスクで書き方だけが
      違うタグ（"Album (Disc 1)" と "Album [disc 01]"、"Album" と "Album CD1"）は、枚数を増やさない
    - 一部のディスクしかない場合は、ある枚数だけを数える（タグの総枚数は使わない）。2 枚組の 1 枚目だけなら 1 枚

    Returns:
        作品のキーと枚数（1 以上）の辞書。
    """
    folders: dict[str, set[str]] = defaultdict(set)
    disc_numbers: dict[str, set[int]] = defaultdict(set)
    tag_discs: dict[str, set[int]] = defaultdict(set)
    for track in tracks:
        key = album_work_key(track)
        if key is None or track.album is None:
            continue

        folders[key].add(track.rel_path.rpartition("/")[0])
        tag_discs[key].add(_album_tag_disc(track.album))
        if track.disc_number is not None:
            disc_numbers[key].add(track.disc_number)

    return {key: max(len(paths), len(disc_numbers[key]), len(tag_discs[key])) for key, paths in folders.items()}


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


class AlbumQuota:
    """自動選曲で、作品ごとに選んだ曲数を数え、上限（`album_track_limit`）を超えないようにする。

    アルバムタグがない曲（`album_work_key` が None）は数えず、常に選べる。
    """

    def __init__(self, per_disc_limit: int, disc_counts: Mapping[str, int]) -> None:
        """どの作品も 0 曲の状態から数え始める。

        Args:
            per_disc_limit: CD 1 枚あたりの上限（N）。
            disc_counts: ライブラリ全体から求めた作品ごとの枚数（`album_work_disc_counts`）。
                含まれない作品は 1 枚とする。

        Raises:
            ValueError: N が 1 未満の場合。
        """
        if per_disc_limit < 1:
            raise ValueError("per_disc_limit must be at least 1")

        self._per_disc_limit = per_disc_limit
        self._disc_counts = disc_counts
        self._chosen: Counter[str] = Counter()

    def try_add(self, track: TrackMetadata) -> bool:
        """曲を選べるなら作品の曲数に数えて True を、作品の上限に達していれば数えずに False を返す。"""
        key = album_work_key(track)
        if key is None:
            return True

        if self._chosen[key] >= album_track_limit(self._per_disc_limit, self._disc_counts.get(key, 1)):
            return False

        self._chosen[key] += 1
        return True


@dataclass(frozen=True)
class AlbumOverrun:
    """曲の並びのうち、作品の上限を超えている作品。

    Attributes:
        album: 表示に使うアルバム名（並びの中で最初の曲のアルバムタグ）。曲数と上限は複数枚組全体の値のため、
            タグの末尾のディスクの表記は除く（`_display_album`）。
        tracks: 並びに含まれる、その作品の曲数。
        limit: その作品の上限。
    """

    album: str
    tracks: int
    limit: int


def album_overruns(
    tracks: Iterable[TrackMetadata], per_disc_limit: int, disc_counts: Mapping[str, int]
) -> list[AlbumOverrun]:
    """曲の並びのうち、作品の上限を超えている作品を、並びに最初に現れる順に返す。

    手動で追加した曲は上限に関係なく追加できるため、編集後の並びが上限を超えていることを示すのに使う。

    Args:
        tracks: 曲の並び。
        per_disc_limit: CD 1 枚あたりの上限（N）。
        disc_counts: ライブラリ全体から求めた作品ごとの枚数。含まれない作品は 1 枚とする。
    """
    counts: Counter[str] = Counter()
    names: dict[str, str] = {}
    for track in tracks:
        key = album_work_key(track)
        if key is None or track.album is None:
            continue

        counts[key] += 1
        names.setdefault(key, _display_album(track.album))

    overruns = []
    for key, name in names.items():
        limit = album_track_limit(per_disc_limit, disc_counts.get(key, 1))
        if counts[key] > limit:
            overruns.append(AlbumOverrun(name, counts[key], limit))

    return overruns


def count_albums(tracks: Iterable[TrackMetadata]) -> int:
    """曲の並びに含まれる作品（`album_work_key`）の数。アルバムタグがない曲は数えない。"""
    return len({key for track in tracks if (key := album_work_key(track)) is not None})


def _display_album(album: str) -> str:
    """作品の表示名。アルバムタグの末尾のディスクの表記を除く（"Album (Disc 2)" → "Album"）。

    表記の判定は NFKC で正規化した名前で行うが、表示する名前は元のタグの文字のまま（前後の空白だけ除く）にする
    （"ベスト！ (Disc 2)" → "ベスト！"）。表記がない場合と、名前全体が表記の場合は、タグをそのまま表示する。
    """
    base = strip_disc_label(album)
    if not base:
        return album

    # 正規化すると表記を除いた名前になる、元のタグの最も短い先頭部分を表示する
    original = album.strip()
    for end in range(1, len(original) + 1):
        if _normalized_folder_name(original[:end]) == base:
            return original[:end]

    # 文字の正規化が前後の文字にまたがり、元のタグで区切れない場合は、正規化した名前を表示する
    return base


def _album_tag_disc(album: str) -> int:
    """アルバムタグの末尾のディスクの表記が示すディスク番号。

    表記がない場合（名前全体が表記の場合を含む）は 1 枚目とする。
    """
    normalized = _normalized_folder_name(album)
    base = strip_disc_label(normalized)
    if not base:
        return 1

    # base は正規化した名前の先頭部分で、残りに末尾の表記が 1 つだけ含まれる
    [number] = _DISC_NUMBER.findall(normalized[len(base) :])
    return int(number)


def _work_album(album: str) -> str:
    """作品のアルバム名。アルバムタグの末尾のディスクの表記を、フォルダ名と同じ規則（`strip_disc_label`）で除く。

    名前全体がディスクの表記（"CD1" など）の場合は、除くとアルバム名が残らないため、正規化した名前をそのまま使う。
    """
    base = strip_disc_label(album)
    return base if base else _normalized_folder_name(album)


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
