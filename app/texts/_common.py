from collections.abc import Mapping
from dataclasses import dataclass

from app.models import DigestSection
from app.models import DigestStyle
from app.models import FeedbackSignal
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.models import Topic

# NOTE: A text with a name in braces is filled with `str.format`. The names are the same
# in every language, which a test checks. No text holds HTML, so all of them are escaped
# like any other value.


@dataclass(frozen=True, slots=True, kw_only=True)
class DigestTexts:
    top: str
    brief: str
    empty: str
    # Of the stories at the top and of those in brief.
    top_count_one: str
    top_count: str
    brief_count: str
    count_joiner: str
    minutes: str
    day_badge: str
    takes: str
    # The usual labels that a model gives a take, by their English word. The label is
    # shown as it is in English, so that catalogue has none.
    stances: Mapping[str, str]
    unattributed: str
    more: str
    less: str
    quiz: str
    quiz_hint: str
    why: str
    preferences: str
    unsubscribe: str


@dataclass(frozen=True, slots=True, kw_only=True)
class WordedMail:
    subject: str
    request: str
    action: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AccountMailTexts:
    confirm: WordedMail
    login: WordedMail
    unsubscribe: WordedMail
    code: str
    # Said beside the code, since a stranger could ask a reader for it.
    code_warning: str
    # A lifetime and no hour: the timezone of who asks for the first mail is not known.
    limits: str
    code_limits: str
    unsubscribe_limits: str
    not_you: str


@dataclass(frozen=True, slots=True, kw_only=True)
class PageTexts:
    # The frame of every page.
    navigation: str
    preferences: str
    account: str
    log_in: str
    questions: str
    privacy: str
    error_prefix: str
    # Sign-up.
    landing_title: str
    landing_lead: str
    landing_facts: tuple[str, ...]
    sample_title: str
    sample_note: str
    work_email: str
    email: str
    send_link: str
    sign_up_hint: str
    address_invalid: str
    address_foreign: str
    address_joiner: str
    sign_up_paused_title: str
    sign_up_paused: str
    # Login, and the page that waits for the mail.
    login_lead: str
    sent_title: str
    sent_lead: str
    sent_nothing: str
    code_title: str
    code_label: str
    code_hint: str
    code_button: str
    code_wrong: str
    code_spent_title: str
    code_spent: str
    other_address: str
    link_invalid_title: str
    link_invalid: tuple[str, ...]
    new_link: str
    login_confirm: str
    # Login at the identity provider of the company.
    provider_lead: str
    provider_button: str
    provider_sign_up_hint: str
    provider_link_invalid: str
    refused_title: str
    # By the value of `OidcError`.
    refusals: Mapping[str, str]
    write_to_us: str
    # The page on which a reader subscribes.
    subscribe_title: str
    subscribe_address: str
    subscribe_button: str
    consent: str
    consent_version: str
    zone_unchosen: str
    schedule_invalid: str
    # Preferences.
    saved: str
    when: str
    hour: str
    timezone: str
    zones_often: str
    zones_other: str
    regions: Mapping[str, str]
    zone_names: Mapping[str, str]
    language: str
    language_hint: str
    length: str
    styles: Mapping[DigestStyle, str]
    style_hints: Mapping[DigestStyle, str]
    topics: str
    topics_hint: str
    topic_scale: tuple[str, str, str, str, str]
    words: str
    words_hint: str
    words_more: str
    words_less: str
    # Before the stored words, and in their place when there are none.
    words_stored: str
    words_none: str
    sources: str
    sources_hint: str
    source_groups: Mapping[str, str]
    sources_off: str
    source_weight: str
    save: str
    error_timezone: str
    error_hour: str
    error_too_many: str
    error_too_long: str
    error_conflict: str
    error_other: str
    # Before the names of the fields at fault, and between them.
    error_where: str
    name_joiner: str
    # Account.
    logged_in_as: str
    daily_email: str
    is_on: str
    is_off: str
    change_hour: str
    stop: str
    start_again: str
    provider_is_off: str
    provider_start_again: str
    last_emails: str
    no_emails: str
    first_email: str
    untitled_email: str
    states: Mapping[str, str]
    on_its_way: str
    log_out: str
    log_out_here: str
    log_out_everywhere: str
    your_data: str
    download: str
    delete_sure: str
    delete: str
    needs_login: str
    log_in_again: str
    delete_unticked: str
    deleted_title: str
    deleted: str
    # The pages that the links in an email open.
    signal_titles: Mapping[FeedbackSignal, str]
    signal_buttons: Mapping[FeedbackSignal, str]
    signal_effects: Mapping[FeedbackSignal, str]
    your_answer: str
    save_answer: str
    noted_title: str
    noted_feedback: str
    noted_more: str
    noted_less: str
    noted_length: str
    see_preferences: str
    expired_title: str
    expired: str
    gone_title: str
    gone: str
    repeated_title: str
    repeated: str
    link_broken_title: str
    link_broken: str
    unsubscribe_title: str
    unsubscribe_lead: str
    unsubscribe_button: str
    unsubscribe_ask: str
    unsubscribe_sent: str
    older_link_title: str
    older_link: str
    unsubscribed_title: str
    unsubscribed: tuple[str, ...]
    provider_unsubscribed: tuple[str, ...]
    sign_up_again: str
    # Failures.
    cross_site_title: str
    cross_site: str
    try_later_title: str
    try_later: str
    too_many_title: str
    too_many: str
    failed_title: str
    failed: str
    unreadable_title: str
    unreadable: str
    not_found_title: str
    not_found: str
    to_start: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Texts:
    language: ReaderLanguage
    # What the language calls itself.
    name: str
    sections: Mapping[DigestSection, str]
    topics: Mapping[Topic, str]
    questions: Mapping[QuizQuestion, str]
    lengths: Mapping[str, str]
    digest: DigestTexts
    account_mail: AccountMailTexts
    pages: PageTexts
