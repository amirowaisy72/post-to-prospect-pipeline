"""With a country asked for, only groups/pages with proof of that country are kept."""
import pytest

import geo
import sourcing_engine as se

ABOUT = "About this group\nPublic\nAnyone can see who is in the group.\n"


@pytest.mark.parametrize("name,card,about,verdict", [
    ("Pakistan Stock Market", "", ABOUT, "other"),
    ("(20+) Pakistan Stock Market", "9.2K members", ABOUT + "Location\nIndia", "yes"),   # the location wins
    ("Stock Market India", "", ABOUT, "yes"),
    ("Mumbai Traders", "", ABOUT, "yes"),
    ("Stock Market", "", ABOUT + "Karachi, Pakistan\nLocation", "other"),               # value above the label
    ("Stock Market India", "", ABOUT + "Location\nLahore", "other"),
    ("Stock Traders", "", ABOUT + "Contact +91 98765 43210", "yes"),
    ("Stock Traders", "", ABOUT + "WhatsApp +92 300 1234567", "other"),
    ("Stock Traders", "", ABOUT + "Daily NIFTY and Sensex levels", "yes"),
    ("Stock Traders", "", ABOUT + "Only Rs 500", "unknown"),                              # Rs proves nothing
    ("India Pakistan Traders", "", ABOUT, "other"),
    ("Indiana Hoosiers", "", ABOUT, "unknown"),
    ("Stock Traders", "", "", "unknown"),
])
def test_judge(name, card, about, verdict):
    assert geo.judge("india", name, card, about)[0] == verdict


def test_names_that_point_elsewhere_are_not_even_opened():
    assert geo.name_conflict("india", "Karachi Stock Club")
    assert not geo.name_conflict("india", "Stock Club")
    assert not geo.name_conflict("india", "India Pakistan Traders")


def test_typed_country_forms():
    assert geo.resolve(" Bharat ") == "india" and geo.resolve("UK") == "united kingdom"
    assert geo.judge(geo.resolve("Oman"), "Oman Traders")[0] == "yes"
    assert geo.judge("oman", "Dubai Traders")[0] == "other"


def test_search_goes_city_by_city():
    v = se._variants("stock market", "India")
    assert v[0] == "stock market India" and "stock market Mumbai" in v
    assert se._variants("stock market India", "india")[0] == "stock market India"
    assert se._variants("stock market") == se._variants("stock market", "")


def test_about_links():
    assert se.about_url("https://www.facebook.com/groups/1/") == "https://www.facebook.com/groups/1/about"
    assert se.about_url("https://www.facebook.com/profile.php?id=5").endswith("id=5&sk=about")
