"""Key derivation and the one spelling of an address. The golden values were computed
apart from the service, with the HMAC of the standard library: a stored address hash and
a link in a sent email have to stay valid across releases."""

import unicodedata

import pytest
from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st

from app import keys
from app.keys import AddressError
from app.keys import KeyPurpose
from app.result import is_error

FIRST = "test-golden-secret-0123456789"
SECOND = "test-second-secret-0123456789"
GOLDEN = {
    KeyPurpose.LINK: "87a07627f3e71b6c0703ad76ae73d3bf79c6f7aac38a4a24099976b88bfd104d",
    KeyPurpose.CSRF: "f8b3594b2fca3234836a10c20454ab7f360fc0baea88eae35aac23222c680687",
    KeyPurpose.EMAIL_HMAC: (
        "26f72037ac542802c8b2a72d7f1b9539a1df2f844730d5b30051dea5e7b6fe38"
    ),
    KeyPurpose.RATE_LIMIT: (
        "1727c111af96db8bf93ac5bf1e3baccf76a3eeb18d16ceab9b8a636caf2f9a89"
    ),
    KeyPurpose.LOG_HMAC: (
        "17dde5a9f9eefac45ecca2879bbe4139831e3f96f2e6e1f072bf48caed85b182"
    ),
}


class TestHkdf:
    def test_it_gives_the_first_example_of_rfc_5869(self) -> None:
        output = keys.hkdf(
            bytes.fromhex("0b" * 22),
            salt=bytes(range(13)),
            info=bytes(range(0xF0, 0xFA)),
            length=42,
        )

        assert output.hex() == (
            "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf"
            "34007208d5b887185865"
        )

    def test_it_gives_the_third_example_with_neither_salt_nor_info(self) -> None:
        output = keys.hkdf(bytes.fromhex("0b" * 22), salt=b"", info=b"", length=42)

        assert output.hex() == (
            "8da4e775a563c18f715f802a063c5a31b8a11f5c5ee1879ec3454e5f3c738d2d"
            "9d201395faa4b61a96c8"
        )


class TestDerive:
    @pytest.mark.parametrize("purpose", list(KeyPurpose))
    def test_each_purpose_has_the_recorded_key(self, purpose: KeyPurpose) -> None:
        derived = keys.derive(FIRST, purpose)

        assert derived.value.hex() == GOLDEN[purpose]
        assert derived.id == "378b6547"

    def test_the_key_does_not_show_in_its_representation(self) -> None:
        derived = keys.derive(FIRST, KeyPurpose.LINK)

        assert repr(derived) == "DerivedKey(id='378b6547')"

    def test_the_rings_take_each_key_from_the_right_list(self) -> None:
        rings = keys.create_keyrings(
            secret_keys=[FIRST, SECOND], email_hmac_keys=[SECOND]
        )

        assert rings.link == keys.keyring([FIRST, SECOND], KeyPurpose.LINK)
        assert rings.csrf == keys.keyring([FIRST, SECOND], KeyPurpose.CSRF)
        assert rings.rate_limit == keys.keyring([FIRST, SECOND], KeyPurpose.RATE_LIMIT)
        assert rings.log == keys.keyring([FIRST, SECOND], KeyPurpose.LOG_HMAC)
        assert rings.email == keys.keyring([SECOND], KeyPurpose.EMAIL_HMAC)

    def test_a_key_is_found_by_its_id_wherever_it_stands(self) -> None:
        ring = keys.keyring([SECOND, FIRST], KeyPurpose.LINK)

        assert keys.find(ring, "378b6547") == ring[1]
        assert keys.find(ring, "00000000") is None


class TestMac:
    def test_the_hash_of_an_address_is_the_recorded_one(self) -> None:
        key = keys.derive(FIRST, KeyPurpose.EMAIL_HMAC)

        assert keys.mac(key, "reader@example.org") == (
            "f7e1ab19b6c3903dfecd587a6b2af3be32ff125d75fa7360cf94729cafe068a1"
        )

    def test_a_value_written_before_a_rotation_is_still_found(self) -> None:
        old = keys.keyring([FIRST], KeyPurpose.EMAIL_HMAC)
        rotated = keys.keyring([SECOND, FIRST], KeyPurpose.EMAIL_HMAC)
        stored = keys.mac(old[0], "reader@example.org")

        assert keys.mac(rotated[0], "reader@example.org") != stored
        assert stored in keys.macs(rotated, "reader@example.org")
        assert keys.mac_matches(rotated, "reader@example.org", stored)

    def test_another_message_key_or_text_does_not_match(self) -> None:
        ring = keys.keyring([FIRST], KeyPurpose.CSRF)
        good = keys.mac(ring[0], "session-1")

        assert not keys.mac_matches(ring, "session-2", good)

        assert not keys.mac_matches(
            keys.keyring([SECOND], KeyPurpose.CSRF), "session-1", good
        )

        assert not keys.mac_matches(ring, "session-1", "é")
        assert not keys.mac_matches((), "session-1", good)


class TestNormaliseEmail:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("reader@example.org", "reader@example.org"),
            ("  Reader.Name+tag@Example.ORG ", "reader.name+tag@example.org"),
            ("\uff52eader\uff20example\uff0eorg", "reader@example.org"),
            ("a@bücher.example", "a@xn--bcher-kva.example"),
            ("a@XN--BCHER-KVA.example", "a@xn--bcher-kva.example"),
            ("a@bu\u0308cher.example", "a@xn--bcher-kva.example"),
        ],
    )
    def test_spellings_of_one_address_become_one(
        self, text: str, expected: str
    ) -> None:
        assert keys.normalise_email(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "@",
            "reader",
            "reader@",
            "@example.org",
            "reader@example",
            "reader@example..org",
            "reader@-example.org",
            "reader@127.0.0.1",
            "reader@[127.0.0.1]",
            "a..b@example.org",
            ".a@example.org",
            "a@b@example.org",
            '"a b"@example.org',
            "a b@example.org",
            "a,b@example.org",
            "Reader <reader@example.org>",
            "reader@example.org\r\nBcc: other@example.org",
            "reader\0@example.org",
            "reader\u202e@example.org",
            "reader\u200b@example.org",
            "reader@example.org\n",
            "\u00fcser@example.org",
            "us\u0435r@example.org",
            "a" * 65 + "@example.org",
            f"a@{'b' * 64}.org",
        ],
    )
    def test_what_is_not_one_plain_address_is_refused(self, text: str) -> None:
        assert keys.normalise_email(text) is AddressError.INVALID
        assert AddressError.INVALID.service() == "address"

    def test_254_characters_are_accepted_and_255_are_not(self) -> None:
        domain = ".".join(["b" * 61] * 3)
        longest = f"{'a' * 64}@{domain}.org"

        assert len(longest) == 254
        assert keys.normalise_email(longest) == longest
        assert is_error(keys.normalise_email(longest.replace(".org", ".orgs")))

    @given(st.text(max_size=20), st.sampled_from(["example.org", "bücher.example"]))
    @example("ǰ̣", "example.org")
    @example("İ", "example.org")
    @example("ẞ", "example.org")
    def test_a_normalised_address_is_its_own_normal_form(
        self, local: str, domain: str
    ) -> None:
        address = keys.normalise_email(f"{local}@{domain}")

        if not is_error(address):  # smell: a refused text has no normal form
            assert keys.normalise_email(address) == address

            assert not any(
                unicodedata.category(character)[0] in "CZ" for character in address
            )
