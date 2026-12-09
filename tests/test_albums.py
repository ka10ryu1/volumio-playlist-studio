from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from volumio_playlist_studio.albums import (
    AlbumOverrun,
    AlbumQuota,
    album_overruns,
    album_track_limit,
    album_work_disc_counts,
    album_work_key,
    count_albums,
    strip_disc_label,
)
from volumio_playlist_studio.models import TitleSource, TrackMetadata

_BASE = TrackMetadata(
    rel_path="", title="曲", artist="A", album="アルバム", genre=None, year=None, track_number=None,
    duration_sec=200.0, bitrate=None, sample_rate=None, channels=None, codec="flac", file_size=10, mtime_ns=1,
    title_source=TitleSource.TAG, tags_repaired=False, quick_hash=None,
)  # fmt: skip


def _meta(rel_path: str, album: str | None = "アルバム", disc_number: int | None = None) -> TrackMetadata:
    return replace(_BASE, rel_path=rel_path, album=album, disc_number=disc_number)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        # 名前全体がディスクの表記（1 つ上のフォルダにまとめる）
        ("CD1", ""),
        ("cd2", ""),
        ("CD 1", ""),
        ("CD-01", ""),
        ("CD_3", ""),
        ("Disc1", ""),
        ("Disc 02", ""),
        ("DISC2", ""),
        ("disc.2", ""),
        ("disk1", ""),
        ("Disk 10", ""),
        ("ディスク1", ""),
        ("ディスク 2", ""),
        ("ＣＤ１", ""),  # 全角
        ("ﾃﾞｨｽｸ1", ""),  # 半角カナ
        ("CD99", ""),
        ("(Disc 1)", ""),
        # 末尾がディスクの表記（表記を除いた名前のフォルダにまとめる）
        ("Album CD1", "Album"),
        ("Album CD 2", "Album"),
        ("Album (Disc 2)", "Album"),
        ("Album(Disc 2)", "Album"),
        ("Album [Disc1]", "Album"),
        ("Album 【CD2】", "Album"),
        ("Album （Disc 3）", "Album"),  # 全角の括弧
        ("Album - CD2", "Album"),
        ("Album_CD01", "Album"),
        ("Album disk-3", "Album"),
        ("アルバム ディスク1", "アルバム"),
        ("Ａｌｂｕｍ ＣＤ１", "Album"),
        ("Best of CD1", "Best of"),
        ("Live 1999 CD2", "Live 1999"),
        ("Album CD1 CD2", "Album CD1"),  # 末尾の表記だけを除く
    ],
)
def test_disc_label_is_stripped_from_disc_folder_names(name: str, expected: str) -> None:
    assert strip_disc_label(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        "",
        "Album",
        "アルバム",
        "CD",  # 番号がない
        "Disc",
        "CDs",
        "Best of CD",
        "Album Disc",
        "CD0",  # 0 枚目はない
        "Disc 00",
        "Album CD0",
        "CD100",  # 3 桁の番号は扱わない
        "Album CD100",
        "1CD",
        "ACD1",  # 表記の前に区切りがなく、語の一部と区別できない
        "AlbumCD1",
        "Abcd1",
        "アルバムディスク1",
        "CD1 Bonus",  # 表記の後に続きがある名前はアルバム名などの可能性がある
        "Album CD1 Bonus",
        "Disc 1 - Live",
        "Album (Disc 2",  # 括弧が閉じていない・対応していない
        "Album Disc 2)",
        "Album (Disc 2]",
        "Discography",
        "Disco 2",
        "Disk Jockey",
        "DVD1",
        "Album DVD1",
        "Album Vol. 2",
        "ディスク",
    ],
)
def test_other_folder_names_are_not_disc_folders(name: str) -> None:
    assert strip_disc_label(name) is None


@given(
    base=st.from_regex(r"[A-Za-z0-9](?:[A-Za-z0-9 ]*[A-Za-z0-9])?", fullmatch=True),
    separator=st.sampled_from([" ", " - ", "_", " (", " ["]),
    label=st.sampled_from(["CD", "Disc ", "disk", "ディスク"]),
    number=st.integers(min_value=1, max_value=99),
)
def test_strip_disc_label_returns_name_before_trailing_label(
    base: str, separator: str, label: str, number: int
) -> None:
    closing = {" (": ")", " [": "]"}.get(separator, "")

    assert strip_disc_label(f"{base}{separator}{label}{number}{closing}") == base


def test_disc_folders_are_grouped_into_parent_folder() -> None:
    disc1 = _meta("Artist/Album/CD1/01.flac")
    disc2 = _meta("Artist/Album/Disc 2/01.flac")
    same_folder = _meta("Artist/Album/05.flac")

    assert album_work_key(disc1) == album_work_key(disc2) == album_work_key(same_folder)


@pytest.mark.parametrize(
    "folders",
    [
        ["Album CD1", "Album CD2"],
        ["Album (Disc 1)", "Album (Disc 2)"],
        ["Album [CD1]", "Album - CD2"],  # 表記の書き方が違っても、除いた名前が同じならまとめる
        ["Album", "Album CD2"],  # 1 枚目だけ表記がない
        ["ベスト！", "ベスト！ CD2"],  # NFKC で変わる文字（全角の記号）を含む
        ["Ａｌｂｕｍ", "Album (Disc 2)"],  # 全角・半角の違い
        ["ﾍﾞｽﾄ", "ベスト　ディスク2"],  # 半角カナと全角スペース
    ],
)
def test_sibling_folders_with_trailing_disc_label_are_one_work(folders: list[str]) -> None:
    # ディスクごとに取り込み、ディスク番号タグがすべて 1 になっている場合も、フォルダの数で枚数を数える
    tracks = [_meta(f"Artist/{folder}/01.flac", disc_number=1) for folder in folders]

    assert len({album_work_key(t) for t in tracks}) == 1
    assert list(album_work_disc_counts(tracks).values()) == [2]


@pytest.mark.parametrize(
    "rel_paths",
    [
        [
            "Artist/ベスト！/01.flac",
            "Artist/ベスト！/CD2/02.flac",
        ],  # 1 枚目は作品のフォルダ、2 枚目はディスクのフォルダ
        ["Artist/ベスト！/CD1/01.flac", "Artist/ベスト！ CD2/02.flac"],  # ディスクのフォルダと末尾の表記の混在
        ["Artist/Ａｌｂｕｍ/Disc 1/01.flac", "Artist/Album/Disc 2/02.flac"],  # 全角・半角の違い
        ["ﾍﾞｽﾄ/CD1/01.flac", "ベスト/02.flac"],  # ライブラリ直下の作品
    ],
)
def test_disc_folders_and_work_folders_are_compared_in_same_form(rel_paths: list[str]) -> None:
    # ディスクのフォルダ（「CD2」）を除いた親フォルダの名前も、表記のないフォルダと同じ規則でそろえて比べる
    tracks = [_meta(path) for path in rel_paths]

    assert len({album_work_key(t) for t in tracks}) == 1
    assert list(album_work_disc_counts(tracks).values()) == [2]


def test_trailing_disc_label_folders_are_grouped_only_within_same_parent_and_album() -> None:
    base = _meta("Artist A/Album CD1/01.flac")
    other_parent = _meta("Artist B/Album CD2/01.flac")
    other_album = _meta("Artist A/Album CD2/01.flac", album="別のアルバム")
    other_name = _meta("Artist A/Other CD2/01.flac")
    no_separator = _meta("Artist A/AlbumCD2/01.flac")

    keys = [album_work_key(t) for t in (base, other_parent, other_album, other_name, no_separator)]

    assert len(set(keys)) == len(keys)


def test_trailing_disc_label_folder_at_library_root() -> None:
    assert album_work_key(_meta("Album CD1/01.flac")) == album_work_key(_meta("Album/02.flac"))


def test_same_album_name_in_other_folder_is_another_work() -> None:
    first = _meta("Artist A/Best/01.flac", album="Best")
    second = _meta("Artist B/Best/01.flac", album="Best")
    nested = _meta("Artist A/Best/Bonus/01.flac", album="Best")  # ディスクのフォルダではないサブフォルダ

    assert len({album_work_key(first), album_work_key(second), album_work_key(nested)}) == 3


def test_different_album_tags_in_same_folder_are_other_works() -> None:
    # ライブラリの直下などに複数のアルバムの曲が混在する場合
    assert album_work_key(_meta("CD1/01.flac", album="X")) != album_work_key(_meta("CD2/01.flac", album="Y"))


@pytest.mark.parametrize("album", [None, "", "   "])
def test_track_without_album_tag_has_no_work(album: str | None) -> None:
    track = _meta("Artist/Album/CD1/01.flac", album=album)

    assert album_work_key(track) is None
    assert album_work_disc_counts([track]) == {}


def test_disc_count_of_single_disc_album_is_one() -> None:
    tracks = [_meta(f"Artist/Album/{i:02d}.flac") for i in range(1, 6)]

    assert album_work_disc_counts(tracks) == {album_work_key(tracks[0]): 1}


def test_disc_count_from_disc_folders_without_disc_number_tags() -> None:
    tracks = [_meta(f"Artist/Album/CD{disc}/{i:02d}.flac") for disc in (1, 2, 3) for i in (1, 2)]

    assert album_work_disc_counts(tracks) == {album_work_key(tracks[0]): 3}


def test_disc_count_from_disc_folders_when_every_disc_is_tagged_as_disc_1() -> None:
    # ディスクごとに取り込み、ディスク番号タグがすべて 1 になっている場合もフォルダの数で数える
    tracks = [_meta(f"Artist/Album/CD{disc}/01.flac", disc_number=1) for disc in (1, 2)]

    assert list(album_work_disc_counts(tracks).values()) == [2]


def test_disc_count_from_disc_number_tags_in_single_folder() -> None:
    tracks = [_meta(f"Artist/Album/{disc}-{i:02d}.flac", disc_number=disc) for disc in (1, 2) for i in (1, 2, 3)]
    untagged = _meta("Artist/Album/bonus.flac")  # タグのない曲は枚数を増やさない

    assert album_work_disc_counts([*tracks, untagged]) == {album_work_key(untagged): 2}


@pytest.mark.parametrize(
    "rel_paths_and_discs",
    [
        [("Artist/Album/CD1/01.flac", None)],  # 2 枚組の 1 枚目のフォルダだけ
        [("Artist/Album/CD2/01.flac", 2), ("Artist/Album/CD2/02.flac", 2)],  # 2 枚目だけ
        [("Artist/Album/01.flac", 1)],  # 1 フォルダに入れた 2 枚組の 1 枚目だけ
    ],
)
def test_disc_count_counts_only_discs_in_library(rel_paths_and_discs: list[tuple[str, int | None]]) -> None:
    tracks = [_meta(path, disc_number=disc) for path, disc in rel_paths_and_discs]

    assert list(album_work_disc_counts(tracks).values()) == [1]


def test_disc_counts_are_per_work() -> None:
    double = [_meta(f"Artist/Double/CD{disc}/01.flac", album="Double") for disc in (1, 2)]
    single = _meta("Artist/Single/01.flac", album="Single")
    no_album = _meta("Artist/Loose/01.flac", album=None, disc_number=5)

    counts = album_work_disc_counts([*double, single, no_album])

    assert counts == {album_work_key(double[0]): 2, album_work_key(single): 1}


@given(
    folders=st.integers(min_value=1, max_value=5),
    tags=st.lists(st.integers(min_value=1, max_value=9) | st.none(), min_size=1, max_size=20),
    data=st.data(),
)
def test_disc_count_is_order_independent_and_within_bounds(
    folders: int, tags: list[int | None], data: st.DataObject
) -> None:
    tracks = [_meta(f"Artist/Album/CD{i % folders + 1}/{i:02d}.flac", disc_number=d) for i, d in enumerate(tags)]
    shuffled = data.draw(st.permutations(tracks))

    counts = album_work_disc_counts(tracks)

    assert album_work_disc_counts(shuffled) == counts
    assert len(counts) == 1
    (count,) = counts.values()
    used_folders = min(folders, len(tags))
    distinct_tags = len({d for d in tags if d is not None})
    # フォルダの数とタグの値の数のどちらも下回らず、曲数を超えない
    assert max(used_folders, distinct_tags) <= count <= len(tags)


@pytest.mark.parametrize(
    ("per_disc", "expected"),
    [(1, (1, 1, 1)), (2, (2, 3, 4)), (3, (3, 4, 5)), (4, (4, 6, 8)), (5, (5, 7, 9))],
)
def test_album_track_limit_by_disc_count(per_disc: int, expected: tuple[int, int, int]) -> None:
    # 1 枚・2 枚組・3 枚組の上限（issue #66 の表）
    assert tuple(album_track_limit(per_disc, discs) for discs in (1, 2, 3)) == expected


@given(per_disc=st.integers(min_value=1, max_value=50), discs=st.integers(min_value=1, max_value=20))
def test_album_track_limit_properties(per_disc: int, discs: int) -> None:
    limit = album_track_limit(per_disc, discs)

    assert limit >= per_disc
    assert album_track_limit(per_disc, discs + 1) - limit == per_disc // 2
    # 2 枚目以降の加算分は 1 枚目の上限を超えない
    assert limit <= per_disc * discs


@pytest.mark.parametrize(("per_disc", "discs"), [(0, 1), (1, 0), (-1, 2), (2, -1)])
def test_album_track_limit_rejects_values_below_one(per_disc: int, discs: int) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        album_track_limit(per_disc, discs)


@pytest.mark.parametrize(
    "albums",
    [
        ["Album (Disc 1)", "Album (Disc 2)"],
        ["Album", "Album [CD2]"],  # 1 枚目だけ表記がない
        ["Album CD1", "Album - Disc 2"],  # 表記の書き方が違っても、除いた名前が同じならまとめる
        ["Ａｌｂｕｍ（Disc 1）", "Album (Disc 2)"],  # 全角・半角の違い
    ],
)
def test_album_tags_with_trailing_disc_label_in_one_folder_are_one_work(albums: list[str]) -> None:
    # 1 つのフォルダに全ディスクが入り、ディスク番号タグがなく、アルバムタグの末尾の表記だけで分かれている場合
    tracks = [_meta(f"Artist/Album/{i:02d}.flac", album=album) for i, album in enumerate(albums)]

    assert len({album_work_key(t) for t in tracks}) == 1
    assert list(album_work_disc_counts(tracks).values()) == [2]


@pytest.mark.parametrize(
    "albums",
    [
        ["Album (Disc 1)", "Album [Disc 1]"],  # 括弧の種類だけが違う
        ["Album (Disc 1)", "Album (disc 1)"],  # 大文字・小文字だけが違う
        ["Album CD1", "Album CD01"],  # 先頭の 0 の有無だけが違う
        ["Album", "Album (Disc 1)"],  # 表記のないタグは 1 枚目とみなす
        ["Album", "Album", "Album CD 1", "Ａｌｂｕｍ ＣＤ１"],
    ],
)
def test_album_tag_spelling_variants_of_same_disc_do_not_add_discs(albums: list[str]) -> None:
    tracks = [_meta(f"Artist/Album/{i:02d}.flac", album=album) for i, album in enumerate(albums)]

    assert len({album_work_key(t) for t in tracks}) == 1
    assert list(album_work_disc_counts(tracks).values()) == [1]


def test_album_tag_disc_numbers_count_distinct_discs() -> None:
    tracks = [
        _meta("Artist/Album/01.flac", album="Album"),  # 1 枚目
        _meta("Artist/Album/02.flac", album="Album (Disc 1)"),
        _meta("Artist/Album/03.flac", album="Album [CD 02]"),
        _meta("Artist/Album/04.flac", album="Album - disc3"),
        _meta("Artist/Album/05.flac", album="Album CD3"),
    ]

    assert list(album_work_disc_counts(tracks).values()) == [3]


def test_album_tags_with_trailing_disc_label_in_disc_folders_are_one_work() -> None:
    tracks = [
        _meta("Artist/Album CD1/01.flac", album="Album (Disc 1)"),
        _meta("Artist/Album CD1/02.flac", album="Album (Disc 1)"),
        _meta("Artist/Album CD2/01.flac", album="Album (Disc 2)"),
    ]

    assert len({album_work_key(t) for t in tracks}) == 1
    # フォルダの数とアルバムタグの表記の数はどちらも 2 で、2 枚組として数える
    assert list(album_work_disc_counts(tracks).values()) == [2]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Album (Disc 1)", "Other (Disc 2)"),  # 表記を除いた名前が違う
        ("AlbumCD1", "AlbumCD2"),  # 表記の前に区切りがない（語の一部と区別できない）
        ("CD1", "CD2"),  # 名前全体が表記の場合は、除くと名前が残らないため除かない
        ("Album CD1 Bonus", "Album CD2 Bonus"),  # 表記の後に続きがある
    ],
)
def test_album_tags_that_differ_after_stripping_are_other_works(first: str, second: str) -> None:
    assert album_work_key(_meta("Artist/Album/01.flac", album=first)) != album_work_key(
        _meta("Artist/Album/02.flac", album=second)
    )


def test_album_quota_allows_limit_for_disc_count() -> None:
    single = [_meta(f"A/Single/{i:02d}.flac", album="Single") for i in range(6)]
    double = [_meta(f"A/Double/CD{1 + i % 2}/{i:02d}.flac", album="Double") for i in range(8)]
    triple = [_meta(f"A/Triple/Disc {1 + i % 3}/{i:02d}.flac", album="Triple") for i in range(9)]
    quota = AlbumQuota(3, album_work_disc_counts([*single, *double, *triple]))

    # N = 3 なら 1 枚 3 曲・2 枚組 4 曲・3 枚組 5 曲まで。上限を超えた曲は数えない
    assert [quota.try_add(t) for t in single] == [True] * 3 + [False] * 3
    assert [quota.try_add(t) for t in double] == [True] * 4 + [False] * 4
    assert [quota.try_add(t) for t in triple] == [True] * 5 + [False] * 4


def test_album_quota_does_not_limit_tracks_without_album_and_treats_unknown_works_as_single_disc() -> None:
    quota = AlbumQuota(2, {})

    assert all(quota.try_add(_meta(f"Loose/{i:02d}.flac", album=None)) for i in range(5))
    # 枚数が分からない作品（ライブラリの外の曲など）は 1 枚として数え、2 枚組の上限（3 曲）にはしない
    assert [quota.try_add(_meta(f"A/CD{disc}/01.flac")) for disc in (1, 2, 3)] == [True, True, False]


def test_album_quota_counts_each_work_separately() -> None:
    quota = AlbumQuota(1, {})
    first = _meta("Artist A/Best/01.flac", album="Best")
    second = _meta("Artist B/Best/01.flac", album="Best")  # 同じアルバム名でも別のフォルダなら別の作品

    assert quota.try_add(first)
    assert quota.try_add(second)
    assert not quota.try_add(replace(first, rel_path="Artist A/Best/02.flac"))


@pytest.mark.parametrize("per_disc", [0, -1])
def test_album_quota_rejects_limit_below_one(per_disc: int) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        AlbumQuota(per_disc, {})


def test_album_overruns_reports_works_over_limit_in_order_of_appearance() -> None:
    double = [_meta(f"A/Double/CD{disc}/{i:02d}.flac", album="Double") for disc in (1, 2) for i in range(3)]
    single = [_meta(f"A/Single/{i:02d}.flac", album="Single") for i in range(3)]
    within = [_meta(f"A/Within/{i:02d}.flac", album="Within") for i in range(2)]
    loose = [_meta(f"Loose/{i:02d}.flac", album=None) for i in range(5)]
    counts = album_work_disc_counts([*double, *single, *within, *loose])

    # N = 2 なら 1 枚 2 曲・2 枚組 3 曲まで。アルバムタグのない曲は数えない
    overruns = album_overruns([*single, *within, *loose, *double], 2, counts)

    assert overruns == [AlbumOverrun("Single", 3, 2), AlbumOverrun("Double", 6, 3)]
    assert album_overruns([*single[:2], *double[:3], *loose], 2, counts) == []


def test_count_albums_counts_works_excluding_tracks_without_album() -> None:
    tracks = [
        _meta("A/Double/CD1/01.flac", album="Double"),
        _meta("A/Double/CD2/01.flac", album="Double"),
        _meta("A/Best/01.flac", album="Best"),
        _meta("B/Best/01.flac", album="Best"),
        _meta("Loose/01.flac", album=None),
        _meta("Loose/02.flac", album=""),
    ]

    assert count_albums(tracks) == 3
    assert count_albums([]) == 0


def test_album_overruns_shows_album_name_without_disc_label() -> None:
    # 曲数と上限は複数枚組全体の値のため、最初の曲のタグの「(Disc 2)」は表示名から除く
    tracks = [
        _meta("A/Album/01.flac", album="Album (Disc 2)", disc_number=2),
        _meta("A/Album/02.flac", album="Album (Disc 1)", disc_number=1),
        _meta("A/Album/03.flac", album="Album (Disc 1)", disc_number=1),
        _meta("A/Album/04.flac", album="Album (Disc 2)", disc_number=2),
    ]
    whole_label = [_meta(f"B/CD1/{i:02d}.flac", album="CD1") for i in range(2)]
    plain = [_meta(f"C/Best/{i:02d}.flac", album="ベスト！") for i in range(2)]
    # 表記は全角でも除き、名前の全角の記号・空白は正規化せずにタグのまま表示する
    full_width = [
        _meta("D/Live/01.flac", album=" ライブ　〜夏①〜！ （ＣＤ２）"),
        _meta("D/Live/02.flac", album="ライブ 〜夏1〜! (Disc 1)"),
    ]
    # 1 文字（"⒈" は正規化すると "1."）が名前と表記の区切りにまたがり、元のタグで区切れない場合は正規化した名前
    straddling = [_meta(f"E/Live/{i:02d}.flac", album="Live ⒈cd2") for i in range(2)]
    every = [*tracks, *whole_label, *plain, *full_width, *straddling]
    counts = album_work_disc_counts(every)

    # N = 1 なら 2 枚組でも 1 曲まで。名前全体が表記のタグと、表記のないタグはそのまま表示する
    assert album_overruns(every, 1, counts) == [
        AlbumOverrun("Album", 4, 1),
        AlbumOverrun("CD1", 2, 1),
        AlbumOverrun("ベスト！", 2, 1),
        AlbumOverrun("ライブ　〜夏①〜！", 2, 1),
        AlbumOverrun("Live 1", 2, 1),
    ]
