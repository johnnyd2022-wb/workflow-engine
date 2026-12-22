"""ui_shots' mobile guard: a page that scrolls sideways at phone width must fail its shot.

CLAUDE.md makes "no sideways scroll on mobile" a hard rule for UI work, and every page
design pass relies on this check to enforce it, so it has to catch real overflow and leave
deliberately scrollable regions alone. Runs against real Chromium on static HTML: no app,
no database.
"""

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import ui_shots  # noqa: E402

FITS = "<body style='margin:0'><p>Short text that wraps.</p></body>"
OVERFLOWS = "<body style='margin:0'><div id='too-wide' class='card wide' style='width:800px'>x</div></body>"
SCROLLS_INSIDE = (
    "<body style='margin:0'><div id='table-wrap' style='overflow-x:auto'>"
    "<table id='wide-table' style='width:900px'><tr><td>x</td></tr></table></div></body>"
)


@pytest.fixture(scope="module")
def browser(playwright):
    # Share pytest-playwright's driver; starting another sync driver while its
    # event loop is active raises before any overflow assertion can run.
    try:
        browser = playwright.chromium.launch()
    except Exception as error:  # an absent browser is a skip with a reason, not a failure
        pytest.skip(f"Playwright Chromium not installed: {error}")
    yield browser
    browser.close()


@pytest.fixture
def page(browser):
    page = browser.new_page(viewport=ui_shots.PHONE)
    yield page
    page.close()


def test_phone_shot_fails_and_names_the_element_that_sticks_out(page, tmp_path):
    page.set_content(OVERFLOWS)
    with pytest.raises(AssertionError) as raised:
        ui_shots.shot(page, tmp_path, "phone")
    assert "scrolls sideways at 390px" in str(raised.value)
    assert "div#too-wide.card.wide" in str(raised.value)
    assert (tmp_path / "phone.png").exists(), "the shot is saved before failing, so the overflow can be seen"


def test_phone_shot_passes_when_the_page_fits(page, tmp_path):
    page.set_content(FITS)
    assert ui_shots.shot(page, tmp_path, "phone").exists()


def test_a_deliberately_scrolling_inner_region_is_allowed(page, tmp_path):
    page.set_content(SCROLLS_INSIDE)
    assert ui_shots.shot(page, tmp_path, "phone").exists()


@pytest.mark.parametrize("viewport", [ui_shots.LAPTOP, ui_shots.DESKTOP])
def test_wider_layouts_are_not_held_to_the_mobile_rule(browser, tmp_path, viewport):
    page = browser.new_page(viewport=viewport)
    try:
        page.set_content("<body style='margin:0'><div style='width:2400px'>x</div></body>")
        assert ui_shots.shot(page, tmp_path, "wide").exists()
    finally:
        page.close()


@pytest.fixture
def pair_files(tmp_path):
    from PIL import Image

    files = []
    for label, viewport in (("mobile", ui_shots.PHONE), ("laptop", ui_shots.LAPTOP), ("desktop", ui_shots.DESKTOP)):
        for state in ("before", "after"):
            path = tmp_path / f"{label}-{state}.png"
            Image.new("RGB", (viewport["width"], viewport["height"])).save(path)
            files.append(path)
    return files


def test_mr_pairs_validate_before_upload(pair_files):
    files = pair_files
    assert ui_shots.mr_pairs(files) == files
    with pytest.raises(ValueError, match="six"):
        ui_shots.mr_pairs(files[:-1])
    with pytest.raises(ValueError, match="distinct"):
        ui_shots.mr_pairs([files[0], files[0], *files[2:]])
    with pytest.raises(ValueError, match="390"):
        ui_shots.mr_pairs(files[::-1])
    files[-1].write_bytes(b"corrupt")
    with pytest.raises(OSError):
        ui_shots.mr_pairs(files)


def test_mr_table_matches_default_template():
    template = (Path(__file__).resolve().parents[2] / ".gitlab/merge_request_templates/Default.md").read_text()
    assert ui_shots.mr_table(["REPLACE"] * 6) in template
    urls = [f"/uploads/{i}/shot.png" for i in range(6)]
    table = ui_shots.mr_table(urls)
    for i, layout in enumerate(("Mobile", "Laptop", "Desktop")):
        assert f"![{layout} before]({urls[2 * i]}) | ![{layout} after]({urls[2 * i + 1]})" in table


@pytest.mark.parametrize("case", ["invalid", "valid", "failed"])
def test_cmd_upload_pairs(pair_files, case, monkeypatch, capsys):
    def run(argv, **kwargs):
        return SimpleNamespace(stdout="token" if argv[0] == "glab" else "git@gitlab.com:group/project.git")

    uploads = []

    def upload(request, timeout):
        index = len(uploads)
        uploads.append(request.data)
        if case == "failed" and index == 2:
            raise OSError("upload failed")
        return io.BytesIO(json.dumps({"url": f"/uploads/{index}.png"}).encode())

    monkeypatch.setattr(ui_shots.subprocess, "run", run)
    monkeypatch.setattr(ui_shots.urllib.request, "urlopen", upload)
    files = pair_files[::-1] if case == "invalid" else pair_files
    status = ui_shots.cmd_upload(SimpleNamespace(files=files, pairs=True))
    output = capsys.readouterr().out
    if case == "invalid":
        assert status == 2
        assert not uploads
    elif case == "valid":
        assert status == 0
        for body, path in zip(uploads, files, strict=True):
            assert f'filename="{path.name}"'.encode() in body
        assert output.strip() == ui_shots.mr_table([f"/uploads/{i}.png" for i in range(6)])
    else:
        assert status == 1
        assert "| Viewport |" not in output
