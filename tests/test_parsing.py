from pathlib import Path

import pytest

from esn_activity import cli

EXAMPLE = Path(__file__).parent.parent / "examples" / "pub-crawl"


def test_read_event_copy():
    ev = cli.read_event(EXAMPLE)
    assert ev["_copy"].startswith("PUB CRAWL")


def test_count_participants_paid_only_and_volunteers():
    counts, _ = cli.count_participants(EXAMPLE, None)
    # C did not pay -> not counted; NEWBIE and ESNER -> volunteers
    assert counts == {"local": 0, "international": 2, "coordinators": 2, "access_needs": 0}


def test_free_event_counts_everyone(tmp_path):
    (tmp_path / "p.csv").write_text("name,kind,role\nA,ERASMUS,PARTICIPANT\nB,ERASMUS,PARTICIPANT\n")
    counts, _ = cli.count_participants(tmp_path, None)
    assert counts["international"] == 2


def test_membership_fee_is_not_the_paid_column(tmp_path):
    (tmp_path / "p.csv").write_text("name,kind,Membership Fee\nA,ERASMUS,NO\nB,ERASMUS,YES\n")
    counts, _ = cli.count_participants(tmp_path, None)
    assert counts["international"] == 2


@pytest.mark.parametrize("wanted,expected", [
    ("experiential learning", "412"),
    ("Counter Stereotypes & Embrace Cultural Differences", "407"),
])
def test_best_match(wanted, expected):
    opts = {"Counter Stereotypes & Embrace Cultural Differences": "407",
            "Foster Experiential Learning (NFE)": "412"}
    assert cli.best_match(wanted, opts, "objective") == expected


def test_alt_texts_parsing(tmp_path):
    up = tmp_path / "ESN_upload"
    (up / "gallery").mkdir(parents=True)
    (up / "main_1920x460.jpg").touch()
    (up / "gallery" / "gallery_1_main.jpg").touch()
    (up / "alt-texts.txt").write_text("main_1920x460.jpg: Students toasting.\n"
                                      "gallery/gallery_1_main.jpg: Group photo.\n")
    imgs = cli.prepare_images(tmp_path, reuse=True, extra_args=[])
    assert imgs["main"][1] == "Students toasting."
    assert imgs["gallery"][0][1] == "Group photo."
