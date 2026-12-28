from enum import StrEnum

from app import keys
from app.keys import Keyring


class MailBudget(StrEnum):
    """Mails are counted apart by what they are for, so that a flood of one kind leaves
    the others alone."""

    SIGN_UP = "sign_up"
    LOGIN = "login"
    # Logins from a browser that has been logged in to the same account before.
    # Strangers cannot spend this, whatever they ask for in the name of its owner.
    KNOWN_BROWSER = "known_browser"
    UNSUBSCRIBE = "unsubscribe"


def bucket(*parts: str) -> str:
    """What is hashed to name a count in `rate_limits`."""

    return "\n".join(parts)


def of_all_mail(budget: MailBudget) -> tuple[str, str]:
    return ("all-mail", budget)


def buckets_of_all_mail(ring: Keyring) -> tuple[str, ...]:
    """The counts of every budget under every key. Those of one hour add up to the
    account mails that were queued in it."""

    return tuple(
        name
        for budget in MailBudget
        for name in keys.macs(ring, bucket(*of_all_mail(budget)))
    )
