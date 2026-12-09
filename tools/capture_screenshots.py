"""README と docs/SCREENSHOTS.md に載せる画面キャプチャを撮る。

架空のデモデータ（`sample_data.load_demo_library`）を一時フォルダの DB に登録して Streamlit を起動し、
Playwright で各画面を撮影して `docs/images/` に保存する。利用者の `data/` や `.env` の接続先・API キーは使わない。

    uv run playwright install chromium   # 初回のみ
    uv run python tools/capture_screenshots.py

Linux（WSL を含む）では、日本語と中国語の両方のフォントが入っていると、Chromium が漢字・かなの表示に
中国語のフォント（WenQuanYi Zen Hei など）を選ぶことがある。撮影用のブラウザにだけ fontconfig の設定を渡し、
和文を Noto Sans CJK JP で描画する。撮影した画面で日本語以外の CJK フォントが使われていれば失敗させる。
"""

import argparse
import logging
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import numpy as np
from playwright.sync_api import Browser, Locator, Page, ViewportSize, expect, sync_playwright

from volumio_playlist_studio.classify.jev import ENGINE_NAME as JEV_ENGINE
from volumio_playlist_studio.classify.rules import ENGINE_NAME as RULES_ENGINE
from volumio_playlist_studio.config import (
    DATA_DIR_ENV,
    JEV_MOOD_QUESTION_VERSION,
    JEV_QUESTION_VERSION,
    LAN_ADDRESS_ENV,
    LAN_ENV,
    PORT_ENV,
    PROJECT_ROOT,
    TYPESAFE_API_KEY_ENV,
    VOLUMIO_HOST_ENV,
    EvaluationDefaults,
    JevSettings,
    load_app_config,
)
from volumio_playlist_studio.evaluation import select_evaluation_sample
from volumio_playlist_studio.launcher import LOOPBACK, build_command, streamlit_running
from volumio_playlist_studio.models import Attribute, AttributeScore, Genre, Mood
from volumio_playlist_studio.sample_data import DEMO_LIBRARY_ROOT, load_demo_library
from volumio_playlist_studio.storage import analysis as analysis_store
from volumio_playlist_studio.storage import settings_store
from volumio_playlist_studio.storage.custom_moods import CustomMoodDraft, save_custom_mood
from volumio_playlist_studio.storage.database import connect, transaction
from volumio_playlist_studio.storage.evaluations import EvaluationLabel, Verdict, add_to_evaluation_set, save_label
from volumio_playlist_studio.storage.tracks import list_tracks

logger = logging.getLogger(__name__)

DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "docs" / "images"
# PC・タブレット縦向き・スマートフォンの幅で標準レイアウトを確認する。
DESKTOP_VIEWPORT = ViewportSize(width=1280, height=900)
TABLET_VIEWPORT = ViewportSize(width=768, height=1024)
MOBILE_VIEWPORT = ViewportSize(width=390, height=844)
DEVICE_SCALE_FACTOR = 2
STARTUP_TIMEOUT_SEC = 60.0
RENDER_TIMEOUT_MS = 30_000
# グラフ（Vega）は描画完了を DOM から判定しにくいため、スクリプトの実行完了後に少し待つ
SETTLE_MS = 1_500
PLAYLIST_SEED = 2024
PLAYLIST_NAME = "リラックス（サンプル）"
# 評価対象のうち評価済みにする曲数。未評価の曲も残し、画面の「評価済み n 曲」が分かるようにする
EVALUATED_COUNT = 24
# 自由記述の雰囲気の例。Jev には問い合わせず、説明文に合う位置と属性の値を手で決めて登録する。
# 既存の雰囲気と名前が重ならない位置に置く。値の並びは明るさ・エネルギー感・リラックス度・落ち着き・
# 作業 BGM・パーティー・夜の BGM
DEMO_CUSTOM_MOODS: tuple[tuple[str, str, tuple[float, ...]], ...] = (
    ("雨の日曜の午後", "雨の日曜の午後、本を読みながらゆっくり過ごす", (0.35, 0.2, 0.85, 0.8, 0.7, 0.05, 0.5)),
    ("深夜のドライブ", "人の少ない夜の高速道路を、街の灯りを眺めながら走る", (0.35, 0.68, 0.4, 0.35, 0.3, 0.3, 0.9)),
    ("夜明けのランニング", "夜明け前に走り出し、少しずつ気分を上げていく", (0.9, 0.8, 0.2, 0.2, 0.2, 0.5, 0.05)),
)
# 雰囲気の作成欄に入力しておく例（作成ボタンは押さない）
CUSTOM_MOOD_EXAMPLE = ("海辺の夕暮れ", "夕暮れの海辺を散歩しながら、少し切ない気分で")
CIRCLE_CENTER = "雨の日曜の午後"
# 「アーティストで選ぶ」で選ぶアーティスト（サンプルデータの架空のアーティスト）
ARTIST_EXAMPLES = ("Example Jazz Trio", "Fictional Folk Duo")
# 同じアルバムの曲数の上限（CD 1 枚の場合）。入力欄の初期値と同じ値で、枚数ごとの計算結果も撮る
ALBUM_LIMIT = 2
ALBUM_LIMIT_SUMMARY = "1 枚：2 曲／2 枚組：合計 3 曲／3 枚組：合計 4 曲"
# 年代の条件の例。「多めにする」で、既定の雰囲気（リラックス）に合う曲が多い年代を複数選ぶ
ERA_DECADES = (1970, 1980)
ERA_SUMMARY = "指定中: 1970・1980 年代を多め"
# サンプルデータの曲名（「サンプル曲 <アルバムの番号>-<曲番号>」）から、アルバムの番号までを取り出す
DEMO_TITLE_ALBUM = re.compile(r"\d+\. (?P<album>サンプル曲 \d+-)\d+ — ")
# Jev を使う入力欄を表示するためだけの架空の API キー。実在のキーではなく、Jev には送らない
PLACEHOLDER_API_KEY = "placeholder-for-screenshots"
# 欧文は Noto Sans のまま、欧文フォントにない文字は日本語のフォントで描画させる。
# lang を ja にするのは、文字単位のフォールバックでも日本語の字形を持つフォントを選ばせるため。
FONTCONFIG_TEMPLATE = """<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>
  <match target="pattern">
    <edit name="lang" mode="assign" binding="strong"><string>ja</string></edit>
  </match>
  <alias binding="strong">
    <family>sans-serif</family>
    <prefer><family>Noto Sans</family><family>Noto Sans CJK JP</family></prefer>
  </alias>
  <alias binding="strong">
    <family>serif</family>
    <prefer><family>Noto Serif</family><family>Noto Serif CJK JP</family></prefer>
  </alias>
  <alias binding="strong">
    <family>monospace</family>
    <prefer><family>Noto Sans Mono</family><family>Noto Sans Mono CJK JP</family></prefer>
  </alias>
</fontconfig>
"""
# 日本語の字形ではない CJK フォント。簡体字・繁体字・ハングル用のものを検出する
NON_JAPANESE_CJK_FONT = re.compile(
    r"CJK (SC|TC|HK|KR)|WenQuanYi|Droid Sans Fallback|AR PL|YaHei|SimSun|SimHei|Malgun|PingFang|Hiragino Sans GB",
    re.IGNORECASE,
)
# 日本語の字形を持つフォント（Linux・Windows・macOS の代表的なもの）
JAPANESE_FONT = re.compile(
    r"CJK JP|\bJP\b|IPA|Yu Gothic|Meiryo|MS (UI )?P?Gothic|Hiragino|Takao|VL Gothic", re.IGNORECASE
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        port: int = sock.getsockname()[1]
        return port


def prepare_database(database_path: Path) -> None:
    """架空の楽曲・分類結果・人手評価を DB に登録し、サンプルデータを表示する状態にする。"""
    conn = connect(database_path)
    try:
        load_demo_library(conn)
        with transaction(conn):
            settings_store.set_value(conn, settings_store.MUSIC_ROOT_KEY, DEMO_LIBRARY_ROOT)

        _seed_evaluations(conn)
    finally:
        conn.close()


def _seed_evaluations(conn: sqlite3.Connection) -> None:
    """精度評価画面の指標が表示されるよう、決まったパターンで人手評価を登録する。"""
    defaults = EvaluationDefaults()
    tracks = list_tracks(conn, DEMO_LIBRARY_ROOT)
    assignments = select_evaluation_sample(tracks, set(), defaults.default_sample_size, 0, defaults)
    classifications = analysis_store.load_classifications(conn, RULES_ENGINE)
    genres = list(Genre)
    moods: list[Mood] = [m for m in Mood if m != Mood.OMAKASE]
    with transaction(conn):
        add_to_evaluation_set(conn, assignments)
        for index, track_id in enumerate(sorted(assignments)[:EVALUATED_COUNT]):
            stored = classifications.get(track_id)
            if stored is None:
                continue

            genre_verdict, genre = _verdict(index, 4, stored.result.genre, genres)
            mood_verdict, mood = _verdict(index, 3, stored.result.mood, moods)
            save_label(
                conn,
                EvaluationLabel(
                    track_id=track_id,
                    split=assignments[track_id],
                    classification_id=stored.id,
                    classification_snapshot=stored.result,
                    genre_verdict=genre_verdict,
                    genre_label=genre,
                    mood_verdict=mood_verdict,
                    mood_label=mood,
                ),
            )


def prepare_mood_database(database_path: Path) -> None:
    """雰囲気マップの撮影用に、`prepare_database` の内容へ Jev の判定結果の例と自由記述の雰囲気を加える。

    明るさは Jev でしか判定しないため、Jev の判定結果がないとマップに曲が載らない。Jev の結果は分類で優先されるため、
    ほかの画面のキャプチャが変わらないよう、別の DB に登録する。
    """
    prepare_database(database_path)
    conn = connect(database_path)
    try:
        _seed_jev_results(conn)
        _seed_custom_moods(conn)
    finally:
        conn.close()


def _seed_jev_results(conn: sqlite3.Connection) -> None:
    """ルールベースの結果に明るさを加えたものを、Jev の判定結果として登録する。Jev には問い合わせない。

    明るさは、パーティー向きなほど明るく、夜の BGM 向きなほど暗いとみなして決め、少しばらつかせる。
    """
    rng = np.random.default_rng(PLAYLIST_SEED)
    with transaction(conn):
        for track_id, stored in sorted(analysis_store.load_classifications(conn, RULES_ENGINE).items()):
            party = stored.result.attribute_value(Attribute.PARTY)
            night = stored.result.attribute_value(Attribute.NIGHT_BGM)
            if party is None or night is None:
                continue

            brightness = float(np.clip(0.2 + 0.6 * party + 0.3 * (1 - night) + rng.normal(0, 0.08), 0, 1))
            attributes = {
                **stored.result.attributes,
                Attribute.BRIGHTNESS: AttributeScore(value=round(brightness, 3), confidence=0.8),
            }
            result = replace(
                stored.result,
                engine=JEV_ENGINE,
                engine_version=JEV_QUESTION_VERSION,
                model=JevSettings().model,
                attributes=attributes,
                notes=[],
            )
            analysis_store.save_classification(conn, track_id, result)


def _seed_custom_moods(conn: sqlite3.Connection) -> None:
    """自由記述の雰囲気の例を登録する。"""
    attributes = (
        Attribute.BRIGHTNESS,
        Attribute.ENERGY,
        Attribute.RELAXATION,
        Attribute.CALMNESS,
        Attribute.WORK_BGM,
        Attribute.PARTY,
        Attribute.NIGHT_BGM,
    )
    with transaction(conn):
        for name, description, values in DEMO_CUSTOM_MOODS:
            scores = {a: AttributeScore(value=v, confidence=0.8) for a, v in zip(attributes, values, strict=True)}
            save_custom_mood(
                conn,
                CustomMoodDraft(
                    name=name,
                    description=description,
                    x=values[0],
                    y=values[1],
                    attributes=scores,
                    expressible=0.9,
                    question_version=JEV_MOOD_QUESTION_VERSION,
                    model=JevSettings().model,
                ),
            )


def _verdict[T: (Genre, Mood)](
    index: int, every: int, predicted: T | None, options: list[T]
) -> tuple[Verdict, T | None]:
    """`every` 曲に 1 曲を「誤り」、それ以外を「正しい」とする。判定がない曲は「判定保留」にする。"""
    if predicted is None:
        return Verdict.PENDING, None

    if index % every != every - 1:
        return Verdict.CORRECT, predicted

    return Verdict.INCORRECT, next(o for o in options if o != predicted)


@contextmanager
def run_app(data_dir: Path, *, show_jev_forms: bool = False) -> Generator[str]:
    """一時フォルダの DB を使って Streamlit を起動し、接続先の URL を返す。

    Args:
        data_dir: DB を置く一時フォルダ。
        show_jev_forms: Jev を使う入力欄を表示するため、API キーに架空の値を設定する。
            Jev と通信するのはボタンを押したときだけで、撮影ではそのボタンを押さない。
    """
    port = _free_port()
    env = dict(os.environ)
    # .env は既存の環境変数を上書きしないため、空文字を設定して利用者の接続先・API キー・LAN 設定を読ませない
    env.update(
        {
            DATA_DIR_ENV: str(data_dir),
            PORT_ENV: str(port),
            TYPESAFE_API_KEY_ENV: PLACEHOLDER_API_KEY if show_jev_forms else "",
            VOLUMIO_HOST_ENV: "",
            LAN_ENV: "",
            LAN_ADDRESS_ENV: "",
        }
    )
    # 開発者向けの「Deploy」ボタンなどは利用者の操作に関係しないため、キャプチャでは表示しない
    command = [*build_command(load_app_config(env)), "--client.toolbarMode", "viewer"]
    process = subprocess.Popen(command, cwd=PROJECT_ROOT, env=env, stdout=subprocess.DEVNULL)  # noqa: S603 - 引数は固定値と設定値のみ
    try:
        deadline = time.monotonic() + STARTUP_TIMEOUT_SEC
        while not streamlit_running(port):
            if process.poll() is not None:
                raise RuntimeError(f"streamlit exited: code={process.returncode}")

            if time.monotonic() > deadline:
                raise TimeoutError("streamlit did not start")

            time.sleep(0.5)

        logger.info("streamlit started: port=%d", port)
        yield f"http://{LOOPBACK}:{port}"
    finally:
        process.terminate()
        process.wait(timeout=15)


def browser_env(work_dir: Path) -> dict[str, str | float | bool]:
    """撮影用のブラウザに渡す環境変数を作る。Linux では和文を日本語のフォントで描画させる設定を加える。"""
    env: dict[str, str | float | bool] = dict(os.environ)
    if not sys.platform.startswith("linux"):
        return env

    config = work_dir / "fonts.conf"
    config.write_text(FONTCONFIG_TEMPLATE, encoding="utf-8")
    env["FONTCONFIG_FILE"] = str(config)
    return env


def check_japanese_fonts(fonts: Iterable[str]) -> None:
    """画面の描画に使われたフォントに、日本語以外の CJK フォントが含まれていないことを確認する。

    Raises:
        RuntimeError: 日本語以外の CJK フォントが使われた場合、または日本語のフォントが使われていない場合。
    """
    used = set(fonts)
    wrong = sorted(f for f in used if NON_JAPANESE_CJK_FONT.search(f))
    if wrong:
        raise RuntimeError(f"non-Japanese CJK font is used: fonts={wrong}")

    if not any(JAPANESE_FONT.search(f) for f in used):
        raise RuntimeError(f"Japanese font is not used (install fonts-noto-cjk): fonts={sorted(used)}")


def rendered_fonts(page: Page) -> set[str]:
    """ページ名とサイドバーの文字の描画に実際に使われたフォント名を返す。"""
    cdp = page.context.new_cdp_session(page)
    try:
        cdp.send("DOM.enable")
        cdp.send("CSS.enable")
        root = cdp.send("DOM.getDocument")["root"]["nodeId"]
        nodes = cdp.send(
            "DOM.querySelectorAll", {"nodeId": root, "selector": "h1, h1 *, [data-testid='stSidebarNav'] *"}
        )["nodeIds"]
        fonts: set[str] = set()
        for node in nodes:
            for font in cdp.send("CSS.getPlatformFontsForNode", {"nodeId": node})["fonts"]:
                fonts.add(font["familyName"])

        return fonts
    finally:
        cdp.detach()


def wait_for_app(page: Page) -> None:
    """Streamlit のスクリプトの実行が終わり、画面の描画が落ち着くまで待つ。"""
    page.wait_for_selector(
        "[data-testid='stApp'][data-test-script-state='notRunning']", state="attached", timeout=RENDER_TIMEOUT_MS
    )
    page.wait_for_timeout(SETTLE_MS)


def save_full_page(page: Page, path: Path) -> None:
    """画面全体を撮る。

    Streamlit はページ全体ではなく本文の要素がスクロールするため、`full_page` では見えている範囲しか撮れない。
    本文の高さに合わせてビューポートを広げてから撮り、元の大きさに戻す。
    """
    # タブ切り替えや折りたたみの展開直後は、アニメーション完了後の高さで撮影する。
    wait_for_app(page)
    check_layout(page)
    viewport = page.viewport_size
    if viewport is None:
        raise RuntimeError("viewport size is not set")

    height = page.evaluate("document.querySelector(\"[data-testid='stMain']\").scrollHeight")
    page.set_viewport_size({"width": viewport["width"], "height": max(int(height), viewport["height"])})
    wait_for_app(page)
    page.get_by_test_id("stMain").evaluate("element => element.scrollTo(0, 0)")
    page.screenshot(path=path)
    page.set_viewport_size(viewport)
    logger.info("screenshot saved: file=%s", path.name)


def save_viewport(page: Page, path: Path) -> None:
    """見えている範囲だけを撮る。"""
    page.get_by_test_id("stMain").evaluate("element => element.scrollTo(0, 0)")
    check_layout(page)
    page.screenshot(path=path)
    logger.info("screenshot saved: file=%s", path.name)


def open_page(page: Page, base_url: str, url_path: str) -> None:
    """画面を開き、描画が終わるまで待つ。"""
    page.goto(f"{base_url}/{url_path}")
    wait_for_app(page)


def fill_seed(page: Page) -> None:
    """選曲の seed を固定する。初期値は画面を開いた時刻で変わるため、撮り直しても同じ画像になるようにする。"""
    page.get_by_text("詳細設定", exact=True).click()
    page.get_by_label("seed（同じ値なら同じ結果を再現します）").fill(str(PLAYLIST_SEED))
    page.get_by_label("seed（同じ値なら同じ結果を再現します）").press("Enter")
    wait_for_app(page)
    expect(page.get_by_label("seed（同じ値なら同じ結果を再現します）")).to_be_visible()
    expect(page.get_by_label("seed（同じ値なら同じ結果を再現します）")).to_have_value(str(PLAYLIST_SEED))
    page.get_by_text("詳細設定", exact=True).click()


def create_playlist(page: Page) -> None:
    """プレイリスト作成画面で、決まった seed でプレイリストを生成・保存する。"""
    fill_seed(page)
    page.get_by_role("button", name="プレイリストを生成").click()
    wait_for_app(page)
    expect(page.get_by_label("雰囲気", exact=True)).not_to_be_visible()
    # 曲一覧の下の「保存する」から保存タブへ進めることも確認する
    page.get_by_role("button", name="保存する").click()
    wait_for_app(page)
    expect(page.get_by_role("tab", name="3. 保存")).to_have_attribute("aria-selected", "true")
    page.get_by_label("プレイリスト名", exact=True).fill(PLAYLIST_NAME)
    page.get_by_label("プレイリスト名", exact=True).press("Enter")
    wait_for_app(page)
    expect(page.get_by_role("tab", name="3. 保存")).to_have_attribute("aria-selected", "true")
    expect(page.get_by_label("プレイリスト名", exact=True)).to_have_value(PLAYLIST_NAME)
    # 入力を確定しただけでは保存しない。ボタンを一度押すと保存できることも確認する。
    expect(page.get_by_text(f"「{PLAYLIST_NAME}」を保存しました。", exact=False)).not_to_be_visible()
    # 空欄を確定した後に名前を入力し、入力欄からボタンへ直接一度タップしても保存できる。
    page.get_by_label("プレイリスト名", exact=True).fill("")
    page.get_by_label("プレイリスト名", exact=True).press("Enter")
    wait_for_app(page)
    page.get_by_label("プレイリスト名", exact=True).fill(PLAYLIST_NAME)
    page.get_by_role("button", name="プレイリストを保存").click()
    wait_for_app(page)
    expect(page.get_by_role("tab", name="3. 保存")).to_have_attribute("aria-selected", "true")
    expect(page.get_by_text(f"「{PLAYLIST_NAME}」を保存しました。", exact=False)).to_be_visible()


def check_playlist_keyboard(page: Page) -> None:
    """入力確定・フォーカス移動・画面の高さの変化で、編集中のタブと名前を失わないことを確認する。"""
    name = page.get_by_label("プレイリスト名", exact=True)
    name.fill("キーボード操作の確認")
    name.press("Tab")
    wait_for_app(page)
    expect(page.get_by_role("tab", name="3. 保存")).to_have_attribute("aria-selected", "true")
    expect(name).to_have_value("キーボード操作の確認")
    viewport = page.viewport_size
    if viewport is None:
        raise RuntimeError("viewport size is not set")

    # ソフトキーボードそのものは再現できないため、表示領域が縮んで戻るケースを検証する。
    page.set_viewport_size({"width": viewport["width"], "height": viewport["height"] // 2})
    name.focus()
    page.set_viewport_size(viewport)
    expect(page.get_by_role("tab", name="3. 保存")).to_have_attribute("aria-selected", "true")
    expect(name).to_have_value("キーボード操作の確認")
    name.fill(PLAYLIST_NAME)
    name.press("Enter")
    wait_for_app(page)


def check_layout(page: Page) -> None:
    """本文全体の横あふれ・タイトルの折り返し・画面内の例外を検出する。表内のスクロールは許容する。"""
    if page.locator("[data-testid='stException']").count():
        raise RuntimeError("app rendered an exception")

    layout = page.evaluate("""() => {
        const main = document.querySelector('[data-testid="stMain"]');
        const title = document.querySelector('h1');
        const style = getComputedStyle(title);
        return {width: main.clientWidth, scrollWidth: main.scrollWidth,
                titleHeight: title.getBoundingClientRect().height
                    - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom),
                titleLineHeight: parseFloat(style.lineHeight)};
    }""")
    if layout["scrollWidth"] > layout["width"]:
        raise RuntimeError(f"page overflow: {layout}")

    if layout["titleHeight"] > layout["titleLineHeight"] * 1.5:
        raise RuntimeError(f"title wraps: {layout}")

    check_japanese_fonts(rendered_fonts(page))
    logger.info("layout checked: width=%d scroll_width=%d", layout["width"], layout["scrollWidth"])


def capture_pages(page: Page, base_url: str, output_dir: Path, suffix: str) -> None:
    """各画面と、プレイリストの条件・編集・保存の状態を撮る。"""
    for route, name in (
        ("", "dashboard"),
        ("library", "library"),
        ("evaluation", "evaluation"),
        ("settings", "settings"),
    ):
        open_page(page, base_url, route)
        if name == "dashboard":
            check_dashboard_viewport(page)

        save_full_page(page, output_dir / f"{name}{suffix}.png")

    open_page(page, base_url, "library")
    capture_library_filters(page, output_dir / f"library-filters{suffix}.png")
    open_page(page, base_url, "playlist")
    save_full_page(page, output_dir / f"playlist-conditions{suffix}.png")
    save_viewport(page, output_dir / ("playlist-top.png" if not suffix else f"playlist{suffix}.png"))
    generate_button = page.get_by_role("button", name="プレイリストを生成").bounding_box()
    viewport = page.viewport_size
    if (
        generate_button is None
        or viewport is None
        or generate_button["y"] + generate_button["height"] > viewport["height"]
    ):
        raise RuntimeError("generate button is outside the initial viewport")

    create_playlist(page)
    check_playlist_keyboard(page)
    save_full_page(page, output_dir / f"playlist-save{suffix}.png")
    if not suffix:
        check_open_saved_playlist(page)

    page.get_by_role("tab", name="2. 曲を編集").click()
    save_full_page(page, output_dir / ("playlist.png" if not suffix else f"playlist-edit{suffix}.png"))
    if not suffix:
        # 作成画面の状態を確認してから、管理画面に移る
        check_navigation_state(page)

    open_page(page, base_url, "manage")
    expect(page.get_by_text("表の左端で選ぶと", exact=False)).to_be_visible()
    save_full_page(page, output_dir / f"manage{suffix}.png")
    # 保存済みの項目があるホーム画面を記録し、その項目の詳細まで進めることも確認する。
    open_page(page, base_url, "")
    check_dashboard_viewport(page)
    save_full_page(page, output_dir / f"dashboard{suffix}.png")
    page.get_by_role("button", name=PLAYLIST_NAME, exact=True).first.click()
    wait_for_app(page)
    expect(page.get_by_role("heading", name=PLAYLIST_NAME, exact=True)).to_be_visible()
    check_delete_section_below_details(page)
    save_full_page(page, output_dir / f"manage-detail{suffix}.png")
    page.get_by_role("button", name="一覧に戻る", exact=True).click()
    wait_for_app(page)
    expect(page.get_by_text("表の左端で選ぶと", exact=False)).to_be_visible()
    if not suffix:
        open_page(page, base_url, "evaluation")
        page.get_by_role("tab", name="集計・CSV").click()
        save_full_page(page, output_dir / "evaluation-metrics.png")
        page.get_by_role("tab", name="プレイリスト", exact=True).click()
        save_full_page(page, output_dir / "evaluation-playlist.png")
        open_page(page, base_url, "settings")
        page.get_by_role("tab", name="解析・AI").click()
        page.get_by_text("Jev API の設定", exact=True).click()
        page.get_by_text("高度な音響解析設定", exact=True).click()
        save_full_page(page, output_dir / "settings-advanced.png")
        check_settings_keyboard(page)


def capture_library_filters(page: Page, path: Path) -> None:
    """検索0件の案内を撮り、解除後も追加列の表示設定が残ることを確認する。"""
    query = page.get_by_label("検索（曲名・アーティスト・アルバム・ジャンル）", exact=True)
    query.fill("見つからないサンプル曲")
    query.press("Enter")
    wait_for_app(page)
    page.get_by_text("絞り込み・表示項目", exact=True).click()
    detailed = page.get_by_label("アルバム・タグ・ムードも一覧に表示", exact=True)
    # 標準チェックボックスの内部 input ではなく、利用者に見えているラベルを押す。
    page.get_by_text("アルバム・タグ・ムードも一覧に表示", exact=True).click()
    wait_for_app(page)
    expect(detailed).to_be_checked()
    page.get_by_label("解析状況", exact=True).click()
    page.get_by_role("option", name="未解析", exact=True).click()
    wait_for_app(page)
    page.get_by_text("絞り込み・表示項目", exact=True).click()
    expect(page.get_by_text("絞り込み中:", exact=False)).to_contain_text("未解析")
    expect(page.get_by_text("条件に合う曲がありません。", exact=False)).to_be_visible()
    save_full_page(page, path)

    page.get_by_role("button", name="検索・絞り込みを解除", exact=True).click()
    wait_for_app(page)
    expect(query).to_have_value("")
    expect(page.get_by_text("60 / 60 曲を表示", exact=True)).to_be_visible()
    expect(page.get_by_text("絞り込み中:", exact=False)).not_to_be_visible()
    page.get_by_text("絞り込み・表示項目", exact=True).click()
    expect(detailed).to_be_checked()


def check_dashboard_viewport(page: Page) -> None:
    """主要操作と解析概要が初期表示範囲に収まることを確認する。"""
    viewport = page.viewport_size
    if viewport is None:
        raise RuntimeError("viewport is not set")

    for element in (
        page.get_by_role("button", name="プレイリストを作成", exact=True),
        page.get_by_role("button", name="保存したプレイリストを見る", exact=True),
        page.get_by_text("解析失敗 0 曲　／　解析未対応 0 曲", exact=True),
    ):
        bounds = element.bounding_box()
        if bounds is None or bounds["y"] < 0 or bounds["y"] + bounds["height"] > viewport["height"]:
            raise RuntimeError("dashboard action or summary is outside the initial viewport")


def check_open_saved_playlist(page: Page) -> None:
    """保存後の「このプレイリストを開く」で、保存したプレイリストの詳細を開けることを確かめる。

    管理画面で前回「雰囲気」タブを開いていても、「プレイリスト」タブで詳細を表示することを実ブラウザで確認し、
    サイドバーから作成画面に戻る。
    """
    page.get_by_role("button", name="プレイリスト管理を開く", exact=True).click()
    wait_for_app(page)
    page.get_by_role("tab", name="雰囲気", exact=True).click()
    wait_for_app(page)
    page.get_by_role("link", name="プレイリスト作成").click()
    wait_for_app(page)
    page.get_by_role("tab", name="3. 保存").click()
    page.get_by_role("button", name="このプレイリストを開く", exact=True).click()
    wait_for_app(page)
    expect(page.get_by_role("tab", name="プレイリスト", exact=True)).to_have_attribute("aria-selected", "true")
    expect(page.get_by_role("heading", name=PLAYLIST_NAME, exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="一覧に戻る", exact=True)).to_be_visible()
    page.get_by_role("link", name="プレイリスト作成").click()
    wait_for_app(page)


def check_delete_section_below_details(page: Page) -> None:
    """開いたプレイリストで、曲目・登録欄の後に、閉じた削除欄があることを確かめる。"""
    section = page.get_by_text("プレイリストの削除", exact=True)
    expect(section).to_be_visible()
    expect(page.get_by_text("選んだ 1 件のプレイリストを削除します", exact=True)).to_be_hidden()
    registration = page.get_by_role("heading", name="Volumio に登録", exact=True).bounding_box()
    bounds = section.bounding_box()
    if registration is None or bounds is None or bounds["y"] < registration["y"]:
        raise RuntimeError("delete section is not below the tracks and registration")


def check_settings_keyboard(page: Page) -> None:
    """Enter では設定を保存せず、保存ボタンを押した後も同じタブにいることを確認する。"""
    model = page.get_by_label("モデル", exact=True)
    model.fill("keyboard-test-model")
    model.press("Enter")
    wait_for_app(page)
    saved = page.get_by_text("保存しました。判定基準の変更は、次に Jev で判定した曲から反映されます")
    expect(saved).not_to_be_visible()
    form = page.get_by_test_id("stForm").filter(has=model)
    form.get_by_role("button", name="保存", exact=True).click()
    wait_for_app(page)
    expect(page.get_by_role("tab", name="解析・AI")).to_have_attribute("aria-selected", "true")
    expect(saved).to_be_visible()


def check_navigation_state(page: Page) -> None:
    """同一セッションのページ移動で、保存名・条件・編集結果が維持されることを実ブラウザでも確認する。"""
    page.get_by_role("button", name="好みでない", exact=True).first.click()
    wait_for_app(page)
    selection = page.get_by_test_id("stSelectbox").filter(has=page.get_by_text("並べ替える曲", exact=True))
    before = selection.inner_text()
    page.get_by_role("tab", name="3. 保存").click()
    page.get_by_label("プレイリスト名", exact=True).fill("移動後も保持する名前")
    page.get_by_label("プレイリスト名", exact=True).press("Enter")
    wait_for_app(page)
    page.get_by_role("link", name="ダッシュボード").click()
    wait_for_app(page)
    page.get_by_role("button", name="プレイリストを作成").click()
    wait_for_app(page)
    if selection.inner_text() != before:
        raise RuntimeError("playlist changed after navigation")

    page.get_by_role("tab", name="3. 保存").click()
    if page.get_by_label("プレイリスト名", exact=True).input_value() != "移動後も保持する名前":
        raise RuntimeError("playlist name was lost after navigation")

    page.get_by_text("1. 選曲の条件", exact=True).click()
    page.get_by_text("詳細設定", exact=True).click()
    if page.get_by_label("seed（同じ値なら同じ結果を再現します）").input_value() != str(PLAYLIST_SEED):
        raise RuntimeError("playlist seed was lost after navigation")


def capture_custom_moods(browser: Browser, base_url: str, output_dir: Path) -> None:
    """自由記述の雰囲気の作成欄と、その雰囲気を中心にした雰囲気マップを PC の画面幅で撮る。

    `prepare_mood_database` の DB で、`show_jev_forms` を付けて起動したアプリを使う。
    """
    context = browser.new_context(viewport=DESKTOP_VIEWPORT, device_scale_factor=DEVICE_SCALE_FACTOR, locale="ja-JP")
    try:
        page = context.new_page()
        open_page(page, base_url, "manage")
        page.get_by_role("tab", name="雰囲気").click()
        wait_for_app(page)
        name, description = CUSTOM_MOOD_EXAMPLE
        page.get_by_label("名前（マップに表示）", exact=True).fill(name)
        page.get_by_label("説明文", exact=True).fill(description)
        page.get_by_label("説明文", exact=True).blur()
        wait_for_app(page)
        expect(page.get_by_role("button", name="Jev で位置を決めて作成")).to_be_enabled()
        select_first_row(page, page.get_by_test_id("stDataFrame").first, len(DEMO_CUSTOM_MOODS))
        expect(page.get_by_text("マップ上の位置:", exact=False)).to_be_visible()
        save_full_page(page, output_dir / "custom-mood.png")

        open_page(page, base_url, "playlist")
        page.get_by_text("マップの円で選ぶ", exact=True).click()
        wait_for_app(page)
        page.get_by_label("円の中心（雰囲気）", exact=True).click()
        page.get_by_role("option", name=CIRCLE_CENTER, exact=True).click()
        wait_for_app(page)
        expect(page.get_by_text("選ばれる曲: 0 曲", exact=False)).not_to_be_visible()
        save_full_page(page, output_dir / "playlist-circle.png")
    finally:
        context.close()


def capture_artist_playlist(page: Page, base_url: str, output_dir: Path) -> None:
    """「アーティストで選ぶ」でアーティストを選んだ条件の欄を撮り、その条件で生成できることを確かめる。"""
    open_page(page, base_url, "playlist")
    page.get_by_text("アーティストで選ぶ", exact=True).click()
    wait_for_app(page)
    fill_seed(page)
    artists = page.get_by_label("アーティスト（複数選べます）", exact=True)
    for name in ARTIST_EXAMPLES:
        artists.click()
        artists.fill(name)
        page.get_by_role("option", name=name, exact=False).click()
        wait_for_app(page)

    # 選択欄の候補一覧を閉じてから撮る
    page.keyboard.press("Escape")
    wait_for_app(page)
    for name in ARTIST_EXAMPLES:
        expect(page.get_by_text(name, exact=False).first).to_be_visible()

    save_full_page(page, output_dir / "playlist-artist.png")
    page.get_by_role("button", name="プレイリストを生成").click()
    wait_for_app(page)
    expect(page.get_by_role("heading", name=f"{'・'.join(ARTIST_EXAMPLES)}のプレイリスト")).to_be_visible()


def fullest_album(rows: Iterable[str]) -> str:
    """曲一覧の行のうち、最も多く選ばれたアルバムの曲名の接頭辞（「サンプル曲 3-」など）を返す。

    同数なら一覧で先に現れるアルバムを選ぶ。

    Raises:
        RuntimeError: サンプルデータの曲名の行がない場合。
    """
    albums = [match["album"] for row in rows if (match := DEMO_TITLE_ALBUM.match(row))]
    if not albums:
        raise RuntimeError("no demo tracks in the playlist")

    return max(dict.fromkeys(albums), key=albums.count)


def capture_album_limit(page: Page, base_url: str, output_dir: Path) -> None:
    """同じアルバムの曲数を制限した条件の欄と、手動で追加して上限を超えたアルバムの案内を撮る。

    制限すると「雰囲気と長さで選ぶ」の既定の条件でも複数のアルバムから選ばれ、曲数の横にアルバム数が出る。
    最も多く選ばれたアルバム（上限まで選ばれている）の曲を 1 曲追加し、手動の追加は妨げずに案内することを示す。
    """
    open_page(page, base_url, "playlist")
    fill_seed(page)
    page.get_by_text("詳細設定", exact=True).click()
    page.get_by_text("自動選曲で、同じアルバムの曲数を制限する", exact=True).click()
    wait_for_app(page)
    expect(page.get_by_label("CD 1 枚の場合の上限（曲）", exact=True)).to_have_value(str(ALBUM_LIMIT))
    expect(page.get_by_text(ALBUM_LIMIT_SUMMARY, exact=False)).to_be_visible()
    save_full_page(page, output_dir / "playlist-album-limit.png")

    page.get_by_role("button", name="プレイリストを生成").click()
    wait_for_app(page)
    rows = page.locator(".st-key-pl-track-list [data-testid='stText']").all_inner_texts()
    album = fullest_album(rows)
    page.get_by_text("曲を追加する", exact=True).click()
    # 折りたたみを開いた後の描き直しで入力中の文字が消えないよう、落ち着いてから入力する
    wait_for_app(page)
    choice = page.get_by_label("追加する曲", exact=True)
    choice.click()
    # 一覧の絞り込みはキー入力で働くため、まとめて値を入れる fill ではなく 1 文字ずつ入力する
    choice.press_sequentially(album)
    # 候補の一覧は入力のたびに描き直されるため、表示が落ち着いてから選ぶ
    option = page.get_by_role("option", name=album, exact=False).first
    expect(option).to_be_visible()
    page.wait_for_timeout(SETTLE_MS)
    option.click()
    wait_for_app(page)
    page.get_by_role("button", name="追加", exact=True).click()
    wait_for_app(page)
    expect(
        page.get_by_text("同じアルバムの曲数の上限（生成時の条件）を超えているアルバムがあります", exact=False)
    ).to_be_visible()
    save_full_page(page, output_dir / "playlist-album-limit-edit.png")


def capture_era(page: Page, base_url: str, output_dir: Path) -> None:
    """年代を「多めにする」で複数選んだ条件の欄と、生成後の年代の内訳を撮る。

    サンプルデータの年は複数の年代に分かれ、年のタグがない曲もあるため、年代ごとの曲数と年が不明な曲数が表示される。
    """
    open_page(page, base_url, "playlist")
    fill_seed(page)
    page.get_by_label("年代（タグの年）", exact=True).click()
    page.get_by_role("option", name="多めにする", exact=True).click()
    wait_for_app(page)
    for decade in ERA_DECADES:
        # 年代の選択肢には条件に合う曲数が付くため、年代の部分だけで探す
        page.get_by_role("button", name=re.compile(rf"^{decade} 年代（")).click()
        wait_for_app(page)

    expect(page.get_by_text(ERA_SUMMARY, exact=False)).to_be_visible()
    save_full_page(page, output_dir / "playlist-era.png")

    page.get_by_role("button", name="プレイリストを生成").click()
    wait_for_app(page)
    expect(page.get_by_text("タグの年に基づく年代:", exact=False)).to_be_visible()
    save_full_page(page, output_dir / "playlist-era-edit.png")


def select_first_row(page: Page, table: Locator, row_count: int) -> None:
    """表の 1 行目を左端のチェックボックスで選ぶ。

    表は canvas に描かれ、行を DOM から操作できないため、見出しと行の高さが同じとして位置を求めてクリックする。
    """
    box = table.bounding_box()
    if box is None or row_count < 1:
        raise RuntimeError("table has no rows to select")

    row_height = box["height"] / (row_count + 1)
    page.mouse.click(box["x"] + row_height / 2, box["y"] + row_height * 1.5)
    # 表の上にマウスがあると操作用のツールバーが、サイドバーの上にあると折りたたみボタンが表示されるため、
    # 本文の右側の余白に移す
    page.mouse.move(DESKTOP_VIEWPORT["width"] - 20, DESKTOP_VIEWPORT["height"] - 20)
    wait_for_app(page)


def capture_desktop(browser: Browser, base_url: str, output_dir: Path) -> None:
    """PC の画面幅で各画面を撮る。"""
    context = browser.new_context(viewport=DESKTOP_VIEWPORT, device_scale_factor=DEVICE_SCALE_FACTOR, locale="ja-JP")
    try:
        capture_pages(context.new_page(), base_url, output_dir, "")
        capture_artist_playlist(context.new_page(), base_url, output_dir)
        capture_album_limit(context.new_page(), base_url, output_dir)
        capture_era(context.new_page(), base_url, output_dir)
    finally:
        context.close()


def capture_mobile(browser: Browser, base_url: str, output_dir: Path, target: str = "all") -> None:
    """スマートフォン・タブレットの画面幅で各画面を撮る。"""
    for viewport, suffix in ((MOBILE_VIEWPORT, "-mobile"), (TABLET_VIEWPORT, "-tablet")):
        if target != "all" and suffix != f"-{target}":
            continue

        context = browser.new_context(
            viewport=viewport,
            device_scale_factor=DEVICE_SCALE_FACTOR,
            is_mobile=True,
            has_touch=True,
            locale="ja-JP",
        )
        try:
            capture_pages(context.new_page(), base_url, output_dir, suffix)
        finally:
            context.close()


def main(argv: list[str] | None = None) -> int:
    """デモデータで各画面を撮影する。"""
    parser = argparse.ArgumentParser(description="架空のデモデータで画面キャプチャを撮る")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_DIR, help="PNG の保存先")
    parser.add_argument(
        "--viewport",
        choices=["all", "desktop", "mobile", "tablet"],
        default="all",
        help="撮影する画面幅（既定は全サイズ）",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    output_dir: Path = args.output
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vps-screenshots-") as tmp:
        data_dir = Path(tmp)
        prepare_database(load_app_config({DATA_DIR_ENV: str(data_dir)}).database_path)
        with (
            tempfile.TemporaryDirectory(prefix="vps-browser-") as browser_dir,
            run_app(data_dir) as base_url,
            sync_playwright() as playwright,
        ):
            browser = playwright.chromium.launch(env=browser_env(Path(browser_dir)))
            try:
                if args.viewport in {"all", "desktop"}:
                    capture_desktop(browser, base_url, output_dir)

                if args.viewport != "desktop":
                    capture_mobile(browser, base_url, output_dir, args.viewport)
            finally:
                browser.close()

    if args.viewport in {"all", "desktop"}:
        capture_mood_screens(output_dir)

    return 0


def capture_mood_screens(output_dir: Path) -> None:
    """雰囲気マップ用の DB でアプリを起動し直して、自由記述の雰囲気の画面を撮る。"""
    with (
        tempfile.TemporaryDirectory(prefix="vps-screenshots-") as tmp,
        tempfile.TemporaryDirectory(prefix="vps-browser-") as browser_dir,
    ):
        data_dir = Path(tmp)
        prepare_mood_database(load_app_config({DATA_DIR_ENV: str(data_dir)}).database_path)
        with run_app(data_dir, show_jev_forms=True) as base_url, sync_playwright() as playwright:
            browser = playwright.chromium.launch(env=browser_env(Path(browser_dir)))
            try:
                capture_custom_moods(browser, base_url, output_dir)
            finally:
                browser.close()


if __name__ == "__main__":
    sys.exit(main())
