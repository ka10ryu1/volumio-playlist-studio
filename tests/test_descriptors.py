"""音響特徴量を Jev に渡す言葉の区分に変換する処理（descriptors.py）のテスト。"""

from dataclasses import replace

from conftest import CALM

from volumio_playlist_studio.classify.descriptors import describe, descriptor_levels


def test_descriptor_levels_cover_every_described_value() -> None:
    loud = replace(CALM, tempo_bpm=150.0, rms_mean_db=-8.0, onset_rate_per_sec=5.0, zero_crossing_rate_mean=0.2)
    levels = descriptor_levels()

    # 確認用レポートは、この一覧の順で区分を並べて数えるため、describe() と項目の順まで一致させる
    assert list(levels) == list(describe(CALM))
    for features in (CALM, loud):
        for name, value in describe(features).items():
            assert value in levels[name]


def test_descriptor_levels_are_ordered_from_low_to_high() -> None:
    levels = descriptor_levels()

    assert levels["tempo"][0].startswith("very slow")
    assert levels["tempo"][-1].startswith("very fast")
    assert levels["loudness"] == ["very quiet", "quiet", "moderate", "loud", "very loud"]
