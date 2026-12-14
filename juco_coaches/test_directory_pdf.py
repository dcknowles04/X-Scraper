"""Tests for the 3C2A directory PDF parser (text-level; no PDF needed)."""

import pytest

import directory_pdf as D

HEADER = """       Big Eight
        Beavers
                                       AMERICAN RIVER COLLEGE
    Red/White/Blue                                          4700 COLLEGE OAK DR
                                                         SACRAMENTO CA 95841-4286

                                                   College Phone: (916) 484-8011
                                                       www.arcbeavers.com
                                                         LOS RIOS CCD


ADMINISTRATIVE STAFF                                                       (916)""".splitlines()


def test_header():
    info = D.parse_header(HEADER)
    assert info == {"college": "American River College", "conference": "Big 8",
                    "website": "www.arcbeavers.com", "college_phone": "(916) 484-8011",
                    "area": "916"}


@pytest.mark.parametrize("line,expected", [
    ("Baseball: Doug Jumelet..........484-8294.......... jumeled@arc.losrios.edu",
     ("Baseball", "Doug Jumelet", "(916) 484-8294", "jumeled@arc.losrios.edu")),
    ("Baseball: Chris Stevens....... x3456........ cstevens@hancockcollege.edu",
     ("Baseball", "Chris Stevens", "(916) 484-8011 x3456", "cstevens@hancockcollege.edu")),
    ("Baseball: Sam DiMatteo..........724-622-7682.... sam_dimatteo@yahoo.com",
     ("Baseball", "Sam DiMatteo", "(724) 622-7682", "sam_dimatteo@yahoo.com")),
    (" Baseball: Brian Hernandez................ x7117",
     ("Baseball", "Brian Hernandez", "(916) 484-8011 x7117", "")),
    ("Basketball (W): J.R. Matsunami.......484-8441....... matsunj@arc.losrios.edu",
     ("Basketball (W)", "J.R. Matsunami", "(916) 484-8441", "matsunj@arc.losrios.edu")),
])
def test_entries(line, expected):
    assert D.parse_entry(line, D.parse_header(HEADER)) == expected


@pytest.mark.parametrize("title,rank", [
    ("Athletic Director", 0), ("Dean/Director of Athletics", 0), ("InterimDean KHAN/AD", 0),
    ("Int. Dean Kine./Athletics", 1), ("Asst. Athletic Director", None),
    ("Div. Chair/Asst. Athletic Director", None), ("Athletic Trainer", None),
])
def test_ad_titles(title, rank):
    assert D.ad_rank(title) == rank


@pytest.mark.parametrize("raw,name", [
    ("chaffey COLLEGE", "Chaffey College"),
    ("COLLEGE OF THE CANYONS", "College of the Canyons"),
    ("miracosta COLLEGE", "MiraCosta College"),
])
def test_title_case(raw, name):
    assert D.title_case(raw) == name
