"""The tokens of the links in an email: the recorded text of each kind, and properties
over generated claims. The recorded tokens were computed apart from the service."""

import base64
import json
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app import keys
from app import links
from app.keys import KeyPurpose
from app.links import ActionClaims
from app.links import LinkError

FIRST = "test-golden-secret-0123456789"
SECOND = "test-second-secret-0123456789"
RING = keys.keyring([FIRST], KeyPurpose.LINK)
NOW = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
EXPIRY = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
FEEDBACK = ActionClaims(
    purpose="feedback",
    user_id="user-1",
    delivery_id="user-1:2026-11-02",
    scope="more_like_this:event-1:source-1",
    expires_at=EXPIRY,
)
QUIZ = FEEDBACK.model_copy(update={"purpose": "quiz", "scope": "length:more"})
GOLDEN_FEEDBACK = (
    "eyJrIjoiMzc4YjY1NDciLCJwIjoiZmVlZGJhY2siLCJ1IjoidXNlci0xIiwiZCI6InVzZXItMToyMDI2"
    "LTExLTAyIiwicyI6Im1vcmVfbGlrZV90aGlzOmV2ZW50LTE6c291cmNlLTEiLCJlIjoxNzk0ODE5NjAw"
    "fQ.VqLWHt84bklkVWrettnHQCfwtjQJagpxV4aghOSB9lU"
)
GOLDEN_QUIZ = (
    "eyJrIjoiMzc4YjY1NDciLCJwIjoicXVpeiIsInUiOiJ1c2VyLTEiLCJkIjoidXNlci0xOjIwMjYtMTEt"
    "MDIiLCJzIjoibGVuZ3RoOm1vcmUiLCJlIjoxNzk0ODE5NjAwfQ.UKVGebkkY7O03MZwyZ2xzIt-SyWHT"
    "cAS9BVsMN65aOM"
)
GOLDEN_UNSUBSCRIBE = (
    "eyJrIjoiMzc4YjY1NDciLCJwIjoidW5zdWJzY3JpYmUiLCJ1IjoidXNlci0xIn0"
    ".QsVCAdSnuLa9mbp_BmJf-HGi4DbfSLp2hqMJ5FsmkQA"
)
identifiers = st.text(st.characters(exclude_categories=["Cs"]), min_size=1, max_size=20)
actions = st.builds(
    ActionClaims,
    purpose=st.sampled_from(["feedback", "quiz"]),
    user_id=identifiers,
    delivery_id=identifiers,
    scope=identifiers,
    expires_at=st.integers(1, 4_102_444_800).map(
        lambda seconds: datetime.fromtimestamp(seconds, tz=UTC)
    ),
)


def signed(payload: object) -> str:
    """A token with a good signature over any document, which only a fault or a holder
    of the key can make."""

    body = links._to_base64url(json.dumps(payload, separators=(",", ":")).encode())

    return f"{body}.{links._to_base64url(links._signature(RING[0], body))}"


class TestGolden:
    def test_each_purpose_gives_the_recorded_token(self) -> None:
        assert links.sign_action(RING[0], FEEDBACK) == GOLDEN_FEEDBACK
        assert links.sign_action(RING[0], QUIZ) == GOLDEN_QUIZ
        assert links.sign_unsubscribe(RING[0], "user-1") == GOLDEN_UNSUBSCRIBE

    def test_each_recorded_token_verifies(self) -> None:
        assert (
            links.verify_action(RING, GOLDEN_FEEDBACK, purpose="feedback", now=NOW)
            == FEEDBACK
        )

        assert links.verify_action(RING, GOLDEN_QUIZ, purpose="quiz", now=NOW) == QUIZ
        assert links.verify_unsubscribe(RING, GOLDEN_UNSUBSCRIBE) == "user-1"

    def test_an_unsubscribe_token_binds_key_purpose_and_user_only(self) -> None:
        body = GOLDEN_UNSUBSCRIBE.partition(".")[0]

        assert json.loads(base64.urlsafe_b64decode(body + "=")) == {
            "k": "378b6547",
            "p": "unsubscribe",
            "u": "user-1",
        }


class TestVerify:
    @given(actions)
    def test_what_is_signed_verifies_and_is_signed_the_same_again(
        self, claims: ActionClaims
    ) -> None:
        token = links.sign_action(RING[0], claims)
        before = claims.expires_at - timedelta(seconds=1)

        assert links.sign_action(RING[0], claims) == token

        assert (
            links.verify_action(RING, token, purpose=claims.purpose, now=before)
            == claims
        )

        assert (
            links.verify_action(
                RING, token, purpose=claims.purpose, now=claims.expires_at
            )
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
            links.verify_action(RING, changed, purpose="feedback", now=NOW) in refusals
        )

        assert links.verify_unsubscribe(RING, changed) in refusals

    def test_a_token_serves_its_own_purpose_only(self) -> None:
        wrong = LinkError.WRONG_PURPOSE

        assert (
            links.verify_action(RING, GOLDEN_QUIZ, purpose="feedback", now=NOW) is wrong
        )

        assert (
            links.verify_action(RING, GOLDEN_FEEDBACK, purpose="quiz", now=NOW) is wrong
        )

        assert (
            links.verify_action(RING, GOLDEN_UNSUBSCRIBE, purpose="quiz", now=NOW)
            is wrong
        )

        assert links.verify_unsubscribe(RING, GOLDEN_FEEDBACK) is wrong
        assert wrong.service() == "links"

    @pytest.mark.parametrize(
        "token",
        [
            "",
            ".",
            "a",
            "a.b.c",
            f"{GOLDEN_FEEDBACK}=",
            f"{GOLDEN_FEEDBACK}.",
            f" {GOLDEN_FEEDBACK}",
            f"{GOLDEN_FEEDBACK}\n",
            "A" * 3_000 + ".AAAA",
            signed([]),
            signed({"k": "378b6547"}),
            signed({"k": "378b6547", "p": "login", "u": "user-1"}),
            # The right fields in another order, one too many, one missing.
            signed({"p": "feedback", "k": "378b6547", "u": "u", "d": "d", "s": "s"}),
            signed({"k": "378b6547", "p": "unsubscribe", "u": "user-1", "x": 1}),
            signed({"p": "unsubscribe", "k": "378b6547", "u": "user-1"}),
            signed(
                {
                    "p": "feedback",
                    "k": "378b6547",
                    "u": "u",
                    "d": "d",
                    "s": "s",
                    "e": 9_999_999_999,
                }
            ),
        ],
    )
    def test_only_the_canonical_text_of_a_token_is_one(self, token: str) -> None:
        refusals = {LinkError.MALFORMED, LinkError.WRONG_PURPOSE}

        assert links.verify_action(RING, token, purpose="feedback", now=NOW) in refusals
        assert links.verify_unsubscribe(RING, token) in refusals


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


class TestScope:
    def test_the_parts_are_joined_with_colons(self) -> None:
        assert (
            links.join_scope("mute_source", "a:b", "50%") == "mute_source:a%3Ab:50%25"
        )

    @given(st.lists(st.text("ab:%3A25", max_size=8), min_size=1, max_size=4))
    def test_splitting_gives_the_parts_back(self, parts: list[str]) -> None:
        assert links.split_scope(links.join_scope(*parts)) == tuple(parts)
