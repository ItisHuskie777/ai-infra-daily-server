"""Addresses the URL grammar does not produce.

Written after mutation analysis of `canonicalise_url`. The grammar writes lower-case
paths and always a scheme with a host, so three mutants survived: one that stripped a
trailing `X` with the slash, and two that changed what counts as "not an address"."""

import pytest

from app.sources import normalise

pytestmark = pytest.mark.requirement("FR2.1")


class TestPathsEndingInALetter:
    @pytest.mark.parametrize(
        ("url", "canonical"),
        [
            ("https://a.b/docX", "https://a.b/docX"),
            ("https://a.b/docX/", "https://a.b/docX"),
            ("https://a.b/XX//", "https://a.b/XX"),
            ("https://a.b/X", "https://a.b/X"),
        ],
    )
    def test_only_slashes_are_stripped_from_the_end(
        self, url: str, canonical: str
    ) -> None:
        assert normalise.canonicalise_url(url) == canonical


class TestTextThatIsNotAnAddress:
    @pytest.mark.parametrize(
        "text",
        [
            "mailto:",
            "mailto:someone@example.org",
            "tel:+441312345678",
            "//host.example/a?utm_source=x",
            "host.example/a?utm_source=x",
            "/only/a/path/",
        ],
    )
    def test_text_without_a_scheme_or_without_a_host_is_returned_as_it_is(
        self, text: str
    ) -> None:
        assert normalise.canonicalise_url(text) == text
