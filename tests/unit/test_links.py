"""The tokens of the links in an email: the recorded text of each kind, and properties
over generated claims. The recorded tokens were computed apart from the service."""

import base64
from datetime import UTC
from datetime import date as date_type
from datetime import datetime
from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app import keys
from app import links
from app.keys import KeyPurpose
from app.links import ActionClaims
from app.links import FeedbackClaims
from app.links import LinkError
from app.links import QuizClaims
from app.models import FeedbackSignal
from app.models import QuizQuestion
from app.models import ReaderLanguage

FIRST = "test-golden-secret-0123456789"
SECOND = "test-second-secret-0123456789"
RING = keys.keyring([FIRST], KeyPurpose.LINK)
NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
EXPIRY = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
UUID = "0199a1b2-c3d4-7e5f-8a6b-7c8d9e0f1a2b"
FEEDBACK = FeedbackClaims(
    user_id="user-1",
    local_date=date_type(2026, 11, 2),
    expires_at=EXPIRY,
    signal=FeedbackSignal.MORE_LIKE_THIS,
    event_id="event-1",
    source_tag=links.source_tag("source-1"),
)
QUIZ = QuizClaims(
    user_id="user-1",
    local_date=date_type(2026, 11, 2),
    expires_at=EXPIRY,
    question=QuizQuestion.LENGTH,
    answer="more",
)
GOLDEN_FEEDBACK = "ATeLZUcGdXNlci0xCcFq-sYQAQdldmVudC0x_6anRJVhLB83YvwEvBFg63dzduE"
GOLDEN_QUIZ = "AjeLZUcGdXNlci0xCcFq-sYQAwRtb3Jl7x4kdc7yZOEC6JMqTWOQXQ"
GOLDEN_UNSUBSCRIBE = "AzeLZUcGdXNlci0xx_oqB0fj1Db6hM9rPulZqg"
GOLDEN_UNSUBSCRIBE_UUID = "AzeLZUcAAZmhssPUfl-Ka3yNng8aK-h-_x7KHeTZeiZobBdHNEA"
identifiers = st.one_of(
    st.uuids().map(str),
    st.text(st.characters(exclude_categories=["Cs"]), min_size=1, max_size=20),
)
moments = st.integers(1, 4_102_444_800).map(
    lambda seconds: datetime.fromtimestamp(seconds, tz=UTC)
)
days = st.dates(date_type(2020, 1, 1), date_type(2199, 1, 1))
actions = st.one_of(
    st.builds(
        FeedbackClaims,
        user_id=identifiers,
        local_date=days,
        expires_at=moments,
        signal=st.sampled_from(FeedbackSignal),
        event_id=identifiers,
        source_tag=st.one_of(st.just(""), identifiers.map(links.source_tag)),
    ),
    st.builds(
        QuizClaims,
        user_id=identifiers,
        local_date=days,
        expires_at=moments,
        question=st.sampled_from(QuizQuestion),
        answer=identifiers,
    ),
)


def signed(body: bytes) -> str:
    """A token with a good signature over any bytes, which only a fault or a holder of
    the key can make."""

    return links._signed(RING[0], body)


def head(purpose: int) -> bytes:
    return bytes([purpose]) + bytes.fromhex(RING[0].id)


class TestGolden:
    def test_each_purpose_gives_the_recorded_token(self) -> None:
        assert links.sign_action(RING[0], FEEDBACK) == GOLDEN_FEEDBACK
        assert links.sign_action(RING[0], QUIZ) == GOLDEN_QUIZ
        assert links.sign_unsubscribe(RING[0], "user-1") == GOLDEN_UNSUBSCRIBE
        assert links.sign_unsubscribe(RING[0], UUID) == GOLDEN_UNSUBSCRIBE_UUID

    def test_each_recorded_token_verifies(self) -> None:
        feedback = links.verify_action(
            RING, GOLDEN_FEEDBACK, kind=FeedbackClaims, now=NOW
        )

        quiz = links.verify_action(RING, GOLDEN_QUIZ, kind=QuizClaims, now=NOW)

        assert (feedback, quiz) == (FEEDBACK, QUIZ)
        assert FEEDBACK.delivery_id == "user-1:2026-11-02"
        assert links.verify_unsubscribe(RING, GOLDEN_UNSUBSCRIBE) == "user-1"
        assert links.verify_unsubscribe(RING, GOLDEN_UNSUBSCRIBE_UUID) == UUID

    def test_the_links_of_a_digest_are_short(self) -> None:
        """They were 328 characters each, a third of the message."""

        ids = {"user_id": UUID, "event_id": UUID}
        token = links.sign_action(RING[0], FEEDBACK.model_copy(update=ids))

        assert len(token) == 88
        given = links.with_language(token, ReaderLanguage.ZH)
        assert len(f"/feedback?token={given}") <= links.MAX_FEEDBACK_LINK_LENGTH
        assert len(GOLDEN_UNSUBSCRIBE_UUID) == 51


@pytest.mark.parametrize("language", ReaderLanguage)
def test_a_link_names_the_language_of_its_email(language: ReaderLanguage) -> None:
    given = links.with_language(GOLDEN_UNSUBSCRIBE, language)

    assert links.split_language(given) == (GOLDEN_UNSUBSCRIBE, language)
    assert links.split_language(GOLDEN_UNSUBSCRIBE) == (GOLDEN_UNSUBSCRIBE, None)
    assert links.split_language("x.fr") == ("x.fr", None)


class TestVerify:
    @given(actions)
    def test_what_is_signed_verifies_and_is_signed_the_same_again(
        self, claims: ActionClaims
    ) -> None:
        token = links.sign_action(RING[0], claims)
        before = claims.expires_at - timedelta(seconds=1)
        kind = type(claims)

        assert links.sign_action(RING[0], claims) == token
        assert links.verify_action(RING, token, kind=kind, now=before) == claims

        assert (
            links.verify_action(RING, token, kind=kind, now=claims.expires_at)
            is LinkError.EXPIRED
        )

    @given(identifiers)
    def test_an_unsubscribe_token_gives_back_the_user(self, user_id: str) -> None:
        token = links.sign_unsubscribe(RING[0], user_id)

        assert links.verify_unsubscribe(RING, token) == user_id

    @given(st.data())
    def test_a_token_with_any_character_changed_is_refused(
        self, data: st.DataObject
    ) -> None:
        token = data.draw(st.sampled_from([GOLDEN_FEEDBACK, GOLDEN_UNSUBSCRIBE]))
        position = data.draw(st.integers(0, len(token) - 1))

        other = data.draw(
            st.sampled_from("ABCDEFGHabcdefgh0123456789-_.=~ é").filter(
                lambda character: character != token[position]
            )
        )

        changed = token[:position] + other + token[position + 1 :]
        refusals = {LinkError.MALFORMED, LinkError.BAD_SIGNATURE}

        assert (
            links.verify_action(RING, changed, kind=FeedbackClaims, now=NOW) in refusals
        )

        assert links.verify_unsubscribe(RING, changed) in refusals

    def test_a_token_serves_its_own_purpose_only(self) -> None:
        wrong = LinkError.WRONG_PURPOSE

        assert (
            links.verify_action(RING, GOLDEN_QUIZ, kind=FeedbackClaims, now=NOW)
            is wrong
        )

        assert (
            links.verify_action(RING, GOLDEN_FEEDBACK, kind=QuizClaims, now=NOW)
            is wrong
        )

        assert (
            links.verify_action(RING, GOLDEN_UNSUBSCRIBE, kind=QuizClaims, now=NOW)
            is wrong
        )

        assert links.verify_unsubscribe(RING, GOLDEN_FEEDBACK) is wrong
        assert wrong.service() == "links"

    @pytest.mark.parametrize(
        "token",
        [
            "",
            "a",
            "a.b",
            f"{GOLDEN_UNSUBSCRIBE}=",
            f"{GOLDEN_UNSUBSCRIBE}.",
            f" {GOLDEN_UNSUBSCRIBE}",
            f"{GOLDEN_UNSUBSCRIBE}\n",
            "A" * 3_000,
            # Unknown purpose, no user, an id cut off, an empty id, a byte too many.
            signed(head(9) + b"\x01u"),
            signed(head(3)),
            signed(head(3) + b"\x05user"),
            signed(head(3) + b"\x00short"),
            signed(head(3) + b"\x01uX"),
            signed(head(1) + b"\x01u"),
            # An unknown signal.
            signed(head(1) + b"\x01u" + bytes(6) + b"\x09" + b"\x01e" + bytes(4)),
        ],
    )
    def test_only_the_canonical_text_of_a_token_is_one(self, token: str) -> None:
        refusals = {LinkError.MALFORMED, LinkError.WRONG_PURPOSE}

        assert (
            links.verify_action(RING, token, kind=FeedbackClaims, now=NOW) in refusals
        )

        assert links.verify_unsubscribe(RING, token) in refusals

    def test_spare_bits_of_the_last_character_give_no_second_text(self) -> None:
        data = base64.urlsafe_b64decode(GOLDEN_UNSUBSCRIBE_UUID + "=")
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        last = alphabet.index(GOLDEN_UNSUBSCRIBE_UUID[-1])
        twin = GOLDEN_UNSUBSCRIBE_UUID[:-1] + alphabet[last ^ 1]

        assert base64.urlsafe_b64decode(twin + "=") == data
        assert links.verify_unsubscribe(RING, twin) is LinkError.MALFORMED


class TestRotation:
    def test_a_link_signed_before_a_rotation_works_until_its_key_is_removed(
        self,
    ) -> None:
        rotated = keys.keyring([SECOND, FIRST], KeyPurpose.LINK)
        removed = keys.keyring([SECOND], KeyPurpose.LINK)

        assert links.verify_unsubscribe(rotated, GOLDEN_UNSUBSCRIBE) == "user-1"

        assert (
            links.verify_unsubscribe(removed, GOLDEN_UNSUBSCRIBE)
            is LinkError.BAD_SIGNATURE
        )

        assert (
            links.verify_unsubscribe((), GOLDEN_UNSUBSCRIBE) is LinkError.BAD_SIGNATURE
        )

    def test_a_delivery_pinned_to_the_old_key_gives_the_same_token_afterwards(
        self,
    ) -> None:
        rotated = keys.keyring([SECOND, FIRST], KeyPurpose.LINK)
        pinned = keys.find(rotated, RING[0].id)

        assert pinned is not None
        assert links.sign_action(pinned, FEEDBACK) == GOLDEN_FEEDBACK
        assert links.sign_action(rotated[0], FEEDBACK) != GOLDEN_FEEDBACK
