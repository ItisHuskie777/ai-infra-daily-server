"""Production coverage of the grammars, met by construction: the pinned derivations
of each grammar use every production and every alternative of every terminal. The
property tests run them as explicit examples, so this holds on every run whatever the
generator draws. A grammar that gains an alternative fails here until a derivation of
it is pinned."""

import pytest

from scripts import grammar_coverage
from tests.unit.pipeline.test_untrusted import FRAGMENTS
from tests.unit.pipeline.test_untrusted import FRAGMENTS_COVER
from tests.unit.sources import grammars

_COVERS = {
    "URL": (grammars.URL, grammars.URL_COVER),
    "DATE": (grammars.DATE, grammars.DATE_COVER),
    "COUNT": (grammars.COUNT, grammars.COUNT_COVER),
    "FRAGMENTS": (FRAGMENTS, FRAGMENTS_COVER),
}


@pytest.mark.parametrize("name", list(_COVERS))
def test_the_pinned_derivations_use_every_production_and_alternative(
    name: str,
) -> None:
    grammar, cover = _COVERS[name]
    reader = grammar_coverage.create_reader(grammar.source_grammar)

    found, accepted = grammar_coverage.coverage(reader, cover)

    assert accepted == len(set(cover))
    assert {*reader.productions, *reader.alternatives} - found == set()
