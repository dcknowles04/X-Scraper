"""Offline tests: parsing of PrestoSports / Sidearm style markup, no network."""

from pathlib import Path

import pytest
from bs4 import BeautifulSoup

import scraper as S


def soup(html):
    return BeautifulSoup(html, "lxml")


def seeded_fetcher(tmp_path: Path, pages: dict[str, str | tuple[int, str]]) -> S.Fetcher:
    f = S.Fetcher(cache_dir=tmp_path, offline=True)
    for url, body in pages.items():
        status, text = body if isinstance(body, tuple) else (200, body)
        f._write_cache(url, S.Page(url, status, text))
    return f


# --- emails -----------------------------------------------------------------

def test_emails_mailto_text_and_obfuscated():
    html = """<div>
      <a href="mailto:JSmith@Example-College.edu?subject=hi">Email</a>
      plain: amy.lee@college.edu
      written: bob [at] valley [dot] edu and carl(at)coast(dot)cc(dot)ca(dot)us
      spaced: dan AT mesa DOT edu
    </div>"""
    assert S.emails_in(soup(html)) == [
        "jsmith@example-college.edu", "amy.lee@college.edu",
        "bob@valley.edu", "carl@coast.cc.ca.us", "dan@mesa.edu",
    ]


def test_cloudflare_and_sidearm_split_emails():
    enc = "".join(f"{ord(c) ^ 0x42:02x}" for c in "coach@school.edu")
    html = f"""<div><span class="__cf_email__" data-cfemail="42{enc}">[email&#160;protected]</span>
      <script>var firstHalf = "ted"; var secondHalf = "west.edu";
      document.getElementById('x').href = 'mailto:' + firstHalf + '@' + secondHalf;</script></div>"""
    assert S.emails_in(soup(html)) == ["coach@school.edu", "ted@west.edu"]


def test_plain_at_in_prose_is_not_an_email():
    assert S.emails_in(soup("<p>Coach at Fresno City College since 2010.</p>")) == []


# --- titles & names -----------------------------------------------------------

@pytest.mark.parametrize("title,ok", [
    ("Head Coach", True),
    ("Head Baseball Coach", True),
    ("Head Men's Baseball Coach", True),
    ("Baseball - Head Coach", True),
    ("Associate Head Coach", False),
    ("Assistant Head Coach / Pitching", False),
    ("Head Softball Coach", False),
    ("Assistant Coach", False),
])
def test_head_coach_titles(title, ok):
    assert S.is_head_coach_title(title) is ok


@pytest.mark.parametrize("title,rank", [
    ("Athletic Director", 0),
    ("Director of Athletics", 0),
    ("Dean of Kinesiology & Athletics", 1),
    ("Administrative Assistant to the Athletic Director", None),
    ("Assistant Athletic Director", None),
    ("Head Baseball Coach", None),
])
def test_ad_titles(title, rank):
    assert S.ad_rank(title) == rank


@pytest.mark.parametrize("raw,name", [
    ("John Smith", "John Smith"),
    ("Smith, John", "John Smith"),
    ("Coach Mike O'Neil", "Mike O'Neil"),
    ("Head Coach", None),
    ("Email", None),
    ("559-442-4600", None),
])
def test_names(raw, name):
    assert S.as_name(raw) == name


# --- PrestoSports-style pages -------------------------------------------------

PRESTO_COACHES = """<html><head><title>Baseball Coaches - Valley College</title></head><body>
<nav><a href="/sports/bsb/coaches/index">Coaches</a> Head Coach menu</nav>
<table class="table">
 <tr><th>Name</th><th>Title</th><th>Phone</th><th>Email</th></tr>
 <tr><td><a href="/sports/bsb/coaches/bio_a">Pat Rivera</a></td><td>Head Coach</td>
     <td>(559) 555-0101</td><td><a href="mailto:pat.rivera@valley.edu">pat.rivera@valley.edu</a></td></tr>
 <tr><td><a href="/sports/bsb/coaches/bio_b">Lee Chang</a></td><td>Associate Head Coach</td>
     <td></td><td><a href="mailto:lchang@valley.edu">Email</a></td></tr>
</table></body></html>"""

PRESTO_DIRECTORY = """<html><head><title>Staff Directory</title></head><body>
<table class="table">
 <tr><th colspan="4">Administration</th></tr>
 <tr><td>Morgan Ortiz</td><td>Athletic Director</td><td>(559) 555-0100</td>
     <td><a href="mailto:mortiz@valley.edu">mortiz@valley.edu</a></td></tr>
 <tr><td>Kim Park</td><td>Administrative Assistant to the Athletic Director</td><td></td>
     <td><a href="mailto:kpark@valley.edu">kpark@valley.edu</a></td></tr>
 <tr><th colspan="4">Softball</th></tr>
 <tr><td>Sam Ruiz</td><td>Head Coach</td><td></td>
     <td><a href="mailto:sruiz@valley.edu">sruiz@valley.edu</a></td></tr>
 <tr><th colspan="4">Baseball</th></tr>
 <tr><td>Rivera, Pat</td><td>Head Coach</td><td></td><td>privera [at] valley [dot] edu</td></tr>
</table>
<footer>Athletics Office: (559) 555-0199</footer></body></html>"""


def test_presto_coaches_table():
    people = S.find_people(soup(PRESTO_COACHES), "https://v.edu/sports/bsb/coaches/index",
                           S.is_head_coach_title, True, True)
    assert [(p.name, p.emails, p.phones) for p in people] == [
        ("Pat Rivera", ["pat.rivera@valley.edu"], ["(559) 555-0101"])]


def test_directory_uses_baseball_section_only():
    people = S.find_people(soup(PRESTO_DIRECTORY), "https://v.edu/information/directory/index",
                           S.is_head_coach_title, True, False)
    assert [(p.name, p.emails) for p in people] == [("Pat Rivera", ["privera@valley.edu"])]


def test_scrape_program_found_from_directory(tmp_path):
    base = "https://valley.example/"
    f = seeded_fetcher(tmp_path, {
        base: '<a href="/information/directory/index">Staff Directory</a>',
        base + "sports/bsb/coaches/index": (404, "nope"),
        base + "sports/baseball/coaches": (404, "nope"),
        base + "sports/bsb/coaches": (404, "nope"),
        base + "information/directory/index": PRESTO_DIRECTORY,
    })
    r = S.scrape_program(f, {"college": "Valley", "athletics_url": base})
    assert (r.status, r.head_coach, r.email) == ("found", "Pat Rivera", "privera@valley.edu")
    assert r.source_url == base + "information/directory/index"


def test_scrape_program_fallback_to_ad(tmp_path):
    base = "https://valley.example/"
    directory = PRESTO_DIRECTORY.replace("privera [at] valley [dot] edu", "")
    f = seeded_fetcher(tmp_path, {
        base: '<a href="/information/directory/index">Staff Directory</a>',
        base + "information/directory/index": directory,
    })
    r = S.scrape_program(f, {"college": "Valley", "athletics_url": base})
    assert r.status == "fallback"
    assert r.head_coach == "Pat Rivera"           # name kept, email is the AD's
    assert r.email == "mortiz@valley.edu"
    assert r.phone == "(559) 555-0199"
    assert "athletic director" in "; ".join(r.notes)


def test_scrape_program_not_found(tmp_path):
    base = "https://empty.example/"
    f = seeded_fetcher(tmp_path, {base: "<p>Welcome</p>"})
    r = S.scrape_program(f, {"college": "Empty", "athletics_url": base})
    assert r.status == "not_found" and r.email == ""


def test_email_from_bio_page(tmp_path):
    base = "https://bio.example/"
    coaches = """<html><head><title>Baseball Coaches</title></head><body><table>
      <tr><td>Head Coach</td><th><a href="/sports/baseball/roster/coaches/jo-banks/1">Jo Banks</a></th>
      <td></td></tr></table></body></html>"""
    bio = """<html><body><header><a href="mailto:info@bio.example">x</a></header>
      <main><h1>Jo Banks</h1><a href="mailto:jbanks@bio.edu">Email</a></main></body></html>"""
    f = seeded_fetcher(tmp_path, {
        base: '<a href="/sports/baseball/coaches">Coaches</a>',
        base + "sports/baseball/coaches": coaches,
        base + "sports/baseball/roster/coaches/jo-banks/1": bio,
    })
    r = S.scrape_program(f, {"college": "Bio", "athletics_url": base})
    assert (r.status, r.head_coach, r.email) == ("found", "Jo Banks", "jbanks@bio.edu")


# --- CCCAA program list --------------------------------------------------------

def test_standings_conferences_and_team_links():
    html = """<h3>Big 8 Conference</h3><table>
      <tr><td><a href="/sports/bsb/2025-26/teams/sacramentocity?view=lineup">Sacramento City</a></td></tr>
      <tr><td><a href="/sports/bsb/2025-26/teams/sierra">Sierra</a></td></tr></table>
      <h3>Western State Conference - North</h3><table>
      <tr><td><a href="/sports/bsb/2025-26/teams/cuesta">Cuesta</a></td></tr></table>"""
    sp = soup(html)
    tables = sp.find_all("table")
    assert S._conference_of(tables[0]) == "Big 8"
    assert S._conference_of(tables[1]) == "Western State-North"
    links = S._team_links(tables[0], S.CCCAA_BASE)
    assert links[0] == ("Sacramento City",
                        "https://cccaa.prestosports.com/sports/bsb/2025-26/teams/sacramentocity")


def test_external_site_prefers_labeled_website_link():
    html = """<a href="https://sponsor.example.com/">Sponsor</a>
      <a href="https://www.facebook.com/x">FB</a>
      <a href="https://athletics.cuesta.edu/sports/bsb">Website</a>"""
    page = S.Page("https://cccaa.prestosports.com/sports/bsb/2025-26/teams/cuesta", 200, html)
    assert S.external_site(page, "Cuesta") == "https://athletics.cuesta.edu/"


def test_external_site_ignores_unrelated_unlabeled_links():
    page = S.Page("https://cccaa.prestosports.com/x", 200,
                  '<a href="https://sponsor.example.com/">Sponsor</a>')
    assert S.external_site(page, "Cuesta") is None


# --- caching of errors, block detection ------------------------------------------

def test_cached_error_page_is_ignored(tmp_path):
    f = seeded_fetcher(tmp_path, {"https://x.example/": (403, "<title>Forbidden</title>")})
    assert f._read_cache("https://x.example/") is None
    f2 = seeded_fetcher(tmp_path, {"https://x.example/missing": (404, "nope")})
    assert f2._read_cache("https://x.example/missing").status == 404


@pytest.mark.parametrize("html,blocked", [
    ("<title>Just a moment...</title><script src='/cdn-cgi/challenge-platform/x'></script>", True),
    ("<title>Attention Required! | Cloudflare</title>Sorry, you have been blocked", True),
    ("<title>Forbidden</title>", False),
])
def test_block_detection(html, blocked):
    assert S._looks_blocked(html) is blocked


# --- program list from browser-saved pages -----------------------------------------

@pytest.mark.parametrize("a,b,same", [
    ("Fresno City", "Fresno City College", True),
    ("Mt. San Antonio", "Mt. San Antonio College", True),
    ("College of the Canyons", "Canyons", True),
    ("San Diego City", "San Diego Mesa College", False),
    ("Cerritos", "Cerro Coso", False),
])
def test_same_college(a, b, same):
    assert S.same_college(a, b) is same


def test_programs_from_saved_pages(tmp_path):
    (tmp_path / "standings.html").write_text("""
      <h3>Big 8 Conference</h3><table>
        <tr><td><a href="/sports/bsb/2025-26/teams/sierra">Sierra</a></td></tr>
        <tr><td><a href="https://cccaa.prestosports.com/sports/bsb/2025-26/teams/fresnocity">Fresno City</a></td></tr>
      </table>
      <h3>Coast Conference - South</h3><table>
        <tr><td><a href="/sports/bsb/2025-26/teams/cabrillo">Cabrillo</a></td></tr></table>""")
    (tmp_path / "all teams.html").write_text("""<ul>
        <li><a href="/sports/bsb/2024-25/teams/sierra">Sierra</a>
            <a href="https://www.sierracollegeathletics.com/">Website</a></li>
        <li><a href="/sports/bsb/2025-26/teams/merced">Merced</a></li></ul>""")
    (tmp_path / "members.htm").write_text("""
        <a href="https://fresnocitycollege.example/athletics/">Fresno City College</a>
        <a href="https://www.facebook.com/cccaa">Facebook</a>""")
    rows = {r["college"]: r for r in S.programs_from_saved(tmp_path)}
    assert set(rows) == {"Sierra", "Fresno City", "Cabrillo", "Merced"}
    assert rows["Sierra"]["conference"] == "Big 8"
    assert rows["Sierra"]["athletics_url"] == "https://www.sierracollegeathletics.com/"
    assert rows["Fresno City"]["athletics_url"] == "https://fresnocitycollege.example/"
    assert rows["Cabrillo"]["conference"] == "Coast-South"
    assert rows["Merced"]["conference"] == "" and rows["Merced"]["athletics_url"] == ""
