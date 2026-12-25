"""Properties for the vector helpers, and a measurement of the embedding fake.

The clustering tests plant vectors with a chosen cosine, so they are only as exact as
`planted` is. The last class measures that error against the 0.01 step the boundary
tests use around each threshold.
"""

import math

import numpy
import pytest
from hypothesis import given
from hypothesis import strategies as st
from hypothesis.extra import numpy as numpy_strategies

from app import settings
from app import vectors
from tests.fakes.embeddings import DIMENSIONS
from tests.fakes.embeddings import HashEmbeddings
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import planted_exactly
from tests.fakes.embeddings import steps_around
from tests.fakes.embeddings import unit

SHIPPED_THRESHOLDS = [
    settings.EVENT_SIMILARITY_THRESHOLD,
    settings.SAME_ORIGIN_SIMILARITY_THRESHOLD,
    settings.THREAD_SIMILARITY_THRESHOLD,
    settings.DUPLICATE_SIMILARITY_THRESHOLD,
    settings.REDUNDANCY_SIMILARITY_THRESHOLD,
]

# Components are zero or at least a thousandth: the square of a float32 below about
# 1e-19 underflows, so the length of such a vector is not computed exactly. A real
# embedding has components far above that.
arrays = numpy_strategies.arrays(
    numpy.float32,
    st.integers(1, 32),
    elements=st.floats(-100, 100, width=32).filter(
        lambda value: value == 0.0 or abs(value) >= 1e-3
    ),
)


class TestNormalise:
    @given(vector=arrays)
    def test_a_vector_that_is_not_zero_gets_unit_length(
        self, vector: vectors.Vector
    ) -> None:
        normalised = vectors.normalise(vector)

        if float(numpy.linalg.norm(vector)) == 0.0:
            assert numpy.array_equal(normalised, vector)
        else:
            assert float(numpy.linalg.norm(normalised)) == pytest.approx(1.0, abs=1e-5)
            assert normalised.dtype == numpy.float32

    @given(vector=arrays)
    def test_normalising_twice_changes_nothing_more(
        self, vector: vectors.Vector
    ) -> None:
        once = vectors.normalise(vector)

        assert numpy.allclose(vectors.normalise(once), once, atol=1e-6)

    @given(vector=arrays, scale=st.floats(0.5, 50, width=32))
    def test_the_direction_does_not_depend_on_the_length(
        self, vector: vectors.Vector, scale: float
    ) -> None:
        scaled = (vector * numpy.float32(scale)).astype(numpy.float32)

        assert numpy.allclose(
            vectors.normalise(scaled), vectors.normalise(vector), atol=1e-4
        )

    def test_the_zero_vector_is_returned_as_it_is(self) -> None:
        zero = numpy.zeros(4, dtype=numpy.float32)

        assert vectors.normalise(zero) is zero

    def test_an_example(self) -> None:
        normalised = vectors.normalise(numpy.array([3.0, 4.0], dtype=numpy.float32))

        assert normalised.tolist() == pytest.approx([0.6, 0.8])


class TestCosineSimilarity:
    def test_examples(self) -> None:
        assert vectors.cosine_similarity(unit(0), unit(0)) == 1.0
        assert vectors.cosine_similarity(unit(0), unit(1)) == 0.0
        assert vectors.cosine_similarity(unit(0), -unit(0)) == -1.0

    @given(first=st.integers(0, DIMENSIONS - 1), second=st.integers(0, DIMENSIONS - 1))
    def test_it_is_symmetric(self, first: int, second: int) -> None:
        left, right = (
            planted(0.3, base=first, other=(first + 1) % DIMENSIONS),
            unit(second),
        )

        assert vectors.cosine_similarity(left, right) == vectors.cosine_similarity(
            right, left
        )


class TestEmbeddingFake:
    @given(cosine=st.floats(-1.0, 1.0))
    def test_a_planted_vector_has_the_cosine_asked_for(self, cosine: float) -> None:
        vector = planted(cosine)

        assert vectors.cosine_similarity(vector, unit(0)) == pytest.approx(
            cosine, abs=1e-6
        )

        assert float(numpy.linalg.norm(vector)) == pytest.approx(1.0, abs=1e-6)

    @pytest.mark.parametrize("threshold", [0.66, 0.72, 0.80, 0.95])
    def test_a_step_of_one_hundredth_lands_on_the_intended_side_of_a_threshold(
        self, threshold: float
    ) -> None:
        below = vectors.cosine_similarity(planted(threshold - 0.005), unit(0))
        above = vectors.cosine_similarity(planted(threshold + 0.005), unit(0))

        assert below < threshold < above

    @pytest.mark.parametrize("threshold", [*SHIPPED_THRESHOLDS, 0.75, 0.5])
    def test_the_steps_around_a_threshold_are_adjacent_and_planted_to_the_last_bit(
        self, threshold: float
    ) -> None:
        below, above = steps_around(threshold)

        assert float(below) < threshold <= float(above)
        assert numpy.nextafter(below, numpy.float32(1)) == above

        for cosine in (below, above):
            vector = planted_exactly(cosine)
            # The two ways the service multiplies: one pair, and a matrix by a vector.
            as_pair = vectors.cosine_similarity(vector, unit(0))
            as_rows = numpy.stack([unit(0), vector]) @ unit(0)

            assert as_pair == float(cosine)
            assert float(as_rows[1]) == float(cosine)
            assert float(numpy.linalg.norm(vector)) == pytest.approx(1.0, abs=1e-6)

    @pytest.mark.parametrize("threshold", SHIPPED_THRESHOLDS)
    def test_no_stored_cosine_can_equal_a_threshold_the_service_ships(
        self, threshold: float
    ) -> None:
        """A cosine is a 32-bit float and the threshold a 64-bit one that no 32-bit
        float equals, so with these values `>=` and `>` decide alike. If this fails
        after a threshold is changed, the case of equality has become reachable."""

        below, above = steps_around(threshold)

        assert float(below) < threshold < float(above)

    def test_a_threshold_that_is_a_32_bit_float_can_be_met_exactly(self) -> None:
        _, above = steps_around(0.75)

        assert float(above) == 0.75
        assert vectors.cosine_similarity(planted_exactly(above), unit(0)) == 0.75

    def test_two_planted_vectors_on_different_axes_have_the_product_cosine(
        self,
    ) -> None:
        first = planted(0.9, base=0, other=1)
        second = planted(0.8, base=0, other=2)

        assert vectors.cosine_similarity(first, second) == pytest.approx(0.72, abs=1e-6)

    def test_texts_of_one_story_are_close_and_of_two_stories_are_not(self) -> None:
        fake = HashEmbeddings()
        same = [fake.vector_for(f"[story:a] report {n}") for n in range(20)]
        other = [fake.vector_for(f"[story:b] report {n}") for n in range(20)]

        within = min(
            vectors.cosine_similarity(left, right)
            for index, left in enumerate(same)
            for right in same[index + 1 :]
        )

        across = max(
            abs(vectors.cosine_similarity(left, right))
            for left in same
            for right in other
        )

        assert within > 0.80
        assert across < 0.66
        assert math.isclose(float(numpy.linalg.norm(same[0])), 1.0, abs_tol=1e-5)

    async def test_the_fake_is_deterministic_and_keeps_the_order(self) -> None:
        fake = HashEmbeddings()
        texts = ["one", "[story:x] two", "three"]

        first = await fake.embed(texts)
        second = await HashEmbeddings().embed(texts)

        assert all(numpy.array_equal(a, b) for a, b in zip(first, second, strict=True))
        assert numpy.array_equal(first[1], fake.vector_for("[story:x] two"))
        assert fake.calls == [texts]
