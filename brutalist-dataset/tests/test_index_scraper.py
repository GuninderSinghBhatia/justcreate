from pathlib import Path

from src.common import domain_of
from src.index_scraper import parse_index, to_https

FIXTURE = Path(__file__).parent / "fixtures" / "index_sample.html"


def rows():
    return parse_index(FIXTURE.read_text(encoding="utf-8"))


def test_skips_intro_and_empty_boxes():
    kept, dropped = rows()
    assert len(kept) + len(dropped) == 6


def test_fields_and_https_thumbnail():
    kept, _ = rows()
    diss = next(r for r in kept if r["domain"] == "diss-list.com")
    assert diss == {
        "site_url": "http://www.diss-list.com",
        "domain": "diss-list.com",
        "label": "Disslist",
        "thumbnail_url": "https://brutalistwebsites.com/_img/diss-list.com.jpg",
        "detail_page_url": None,
    }


def test_interview_link_becomes_detail_page_and_leaves_label():
    kept, _ = rows()
    am = next(r for r in kept if r["domain"] == "americanmillenni.al")
    assert am["label"] == "American Millennial"
    assert am["detail_page_url"] == "https://brutalistwebsites.com/americanmillenni.al"


def test_dedupe_by_domain_keeps_first():
    kept, dropped = rows()
    two = [r for r in kept if r["domain"] == "twomuch.studio"]
    assert len(two) == 1 and two[0]["site_url"] == "http://twomuch.studio/christmas"
    assert [d["site_url"] for d in dropped] == ["http://twomuch.studio"]


def test_unicode_domain_is_punycode():
    kept, _ = rows()
    assert any(r["domain"] == "xn--5ca.cc" and r["label"] == "Å" for r in kept)


def test_domain_of():
    assert domain_of("https://WWW.Example.com:8080/a?b") == "example.com"
    assert domain_of("http://sub.example.org/") == "sub.example.org"
    assert to_https("http://brutalistwebsites.com/_img/x.jpg") == "https://brutalistwebsites.com/_img/x.jpg"
    assert to_https("http://other.com/x") == "http://other.com/x"
