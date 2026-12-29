from app.models import DigestSection
from app.models import DigestStyle
from app.models import FeedbackSignal
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.models import Topic
from app.texts._common import AccountMailTexts
from app.texts._common import DigestTexts
from app.texts._common import PageTexts
from app.texts._common import Texts
from app.texts._common import WordedMail

_DIGEST = DigestTexts(
    top="Top stories",
    brief="In brief",
    empty="Nothing new since the last email.",
    top_count_one="1 story",
    top_count="{count} stories",
    brief_count="{count} in brief",
    count_joiner=", ",
    minutes="{count} min",
    day_badge="Day {day}",
    takes="Different takes",
    stances={},
    unattributed="unattributed",
    more="More like this",
    less="Less like this",
    quiz="Shape tomorrow's email",
    quiz_hint="Tap an answer, then save it on the page that opens.",
    why="You signed up for {name}.",
    preferences="Change preferences",
    unsubscribe="Unsubscribe",
)

_ACCOUNT_MAIL = AccountMailTexts(
    confirm=WordedMail(
        subject="Confirm your subscription to {name}",
        request="Somebody asked to send {name} to this address. If it was you, "
        "subscribe on the page behind this link:",
        action="Go to the subscription",
    ),
    login=WordedMail(
        subject="Log in to {name}",
        request="Somebody asked to log in to {name} with this address. If it was you, "
        "use this link:",
        action="Log in",
    ),
    unsubscribe=WordedMail(
        subject="Unsubscribe from {name}",
        request="Somebody asked to stop {name} for this address. If it was you, use "
        "this link:",
        action="Unsubscribe",
    ),
    code="Did you ask in another browser or on another device? Type this code into the "
    "page that is still open there:",
    code_warning="Type it nowhere else and tell it to nobody. We never ask for it.",
    limits="The link works once, within 15 minutes of asking, in the browser in which "
    "you asked for it.",
    code_limits="The link and the code work once, within 15 minutes of asking. The "
    "link opens only in the browser in which you asked for it.",
    unsubscribe_limits="The link works within an hour of asking.",
    not_you="If you did not ask for this, ignore this email. Nothing changes.",
)

_PAGES = PageTexts(
    navigation="Main",
    preferences="Preferences",
    account="Account",
    log_in="Log in",
    questions="Questions:",
    privacy="Privacy notice",
    error_prefix="Error:",
    landing_title="The AI news that matters to your work, once a day",
    landing_lead="Models, infrastructure, research and agents, from some fifty "
    "sources. Each story comes once, in a few lines, with a link to where it began.",
    landing_facts=(
        "Every day at an hour you choose",
        "A few minutes to read",
        "English and Chinese stories, each in its own language",
    ),
    sample_title="What an email looks like",
    sample_note="Example with invented stories",
    work_email="Work email",
    email="Email address",
    send_link="Send me the link",
    sign_up_hint="You subscribe on the page the link opens. Without that, no other "
    "email follows.",
    address_invalid="This is not a full address. It should look like name@example.org.",
    address_foreign="Use your company address. It ends in {domains}.",
    address_joiner=" or ",
    sign_up_paused_title="Sign-up is paused",
    sign_up_paused="We are not taking new readers at the moment. Please try again "
    "later.",
    login_lead="There is no password. We send you a link that logs you in.",
    sent_title="Check your inbox",
    sent_lead="If this address can be used here, an email is on its way. Open its "
    "link in this browser within 15 minutes.",
    sent_nothing="Nothing after a few minutes? Look in the spam folder, then ask "
    "again. We send nothing to an address that refused our emails or reported one "
    "as spam. In that case, write to us at the address below.",
    code_title="Reading the email somewhere else?",
    code_label="Code from the email",
    code_hint="Eight letters. Keep this page open until you have the code.",
    code_button="Continue",
    code_wrong="This code does not match. Compare it with the newest email.",
    code_spent_title="Ask for a new email",
    code_spent="Too many codes did not match. For your safety the emails you asked "
    "for here no longer work.",
    other_address="Use another address",
    link_invalid_title="This link does not work here",
    link_invalid=(
        "It opens only in the browser in which you asked for it. Go back to the page "
        "that is open there and type the code from the email.",
        "An email works once, for 15 minutes. After that, ask for a new one.",
    ),
    new_link="Send me a new link",
    login_confirm="You are about to log in as {email}.",
    provider_lead="You log in with your company account. There is no other password.",
    provider_button="Log in with your company account",
    provider_sign_up_hint="You choose the hour and subscribe on the next page. Without "
    "that, no email follows.",
    provider_link_invalid="It is from an old email, or the page was open for too long. "
    "Log in with your company account instead.",
    refused_title="You are not logged in",
    refusals={
        "cancelled": "The login was cancelled, or your company account may not use "
        "this service. If you did not cancel it, ask your IT department for access.",
        "start_again": "The login took too long, or it was started in another window. "
        "Please start again.",
        "unavailable": "The login service of your company does not answer. Please try "
        "again in a few minutes. The daily email arrives as usual.",
        "busy": "Many people are logging in at this moment. Please try again in a "
        "minute.",
        "misconfigured": "This service and the login service of your company do not "
        "understand each other. Trying again will hardly help. Please write to the "
        "address below.",
        "address_missing": "Your company account has no email address that we can use. "
        "Ask your IT department to add one, then log in again.",
        "address_unverified": "The login service of your company does not confirm that "
        "the email address of your account is yours. Please write to the address "
        "below.",
        "domain": "This service is for company addresses, and the account you chose "
        "has another one. Log in with your company account.",
        "address_taken": "The email address of your account belongs to an older "
        "subscription, perhaps of a colleague who had it before. Please write to the "
        "address below, and we will sort it out.",
        "closed": "Your account here is closed. If you think that is a mistake, "
        "please write to the address below.",
        "suppressed": "Your address refused our emails before or reported one as spam, "
        "so we cannot send you the daily email. To change that, write to the address "
        "below.",
        "paused": "We are not taking new readers at the moment. Please try again "
        "later.",
    },
    write_to_us="Write to {address}",
    subscribe_title="Subscribe",
    subscribe_address="The daily email will go to {email}.",
    subscribe_button="Subscribe",
    consent="By subscribing you agree to receive one email a day with a digest of AI "
    "news. You need not answer the questions in it. If you do, we store your "
    "answers and use them to choose later stories. You can stop at any time with the "
    "link in every email.",
    consent_version="2026-12-29",
    zone_unchosen="Choose your timezone",
    schedule_invalid="Choose an hour and a timezone from the lists.",
    saved="Saved. Your next email uses these choices.",
    when="When",
    hour="Hour",
    timezone="Timezone",
    zones_often="Often chosen",
    zones_other="Other",
    regions={
        "Africa": "Africa",
        "America": "America",
        "Antarctica": "Antarctica",
        "Asia": "Asia",
        "Atlantic": "Atlantic",
        "Australia": "Australia",
        "Europe": "Europe",
        "Indian": "Indian Ocean",
        "Pacific": "Pacific",
    },
    zone_names={},
    language="Language",
    language_hint="Of the emails and these pages. Stories keep their own.",
    length="Length",
    styles={
        DigestStyle.BRIEF: "Short",
        DigestStyle.BALANCED: "Medium",
        DigestStyle.DEEP: "Long",
    },
    style_hints={
        DigestStyle.BRIEF: "Up to 15 stories, 2 minutes",
        DigestStyle.BALANCED: "Up to 28 stories, 3 minutes",
        DigestStyle.DEEP: "Up to 70 stories, 7 minutes",
    },
    topics="Topics",
    topics_hint="Your answers in the email move these too.",
    topic_scale=("Hardly any", "Less", "Normal", "More", "Much more"),
    words="Words",
    words_hint="One word or phrase on each line, at most {count}. English or Chinese.",
    words_more="Show more about",
    words_less="Show less about",
    words_stored="Stored now:",
    words_none="Stored now: nothing",
    sources="Sources",
    sources_hint="Untick a source to leave it out.",
    source_groups={
        "vendor": "Companies and labs",
        "author": "Individual voices",
        "media": "News media",
        "community": "Communities",
        "paper": "Papers",
    },
    sources_off="{count} off",
    source_weight="How much of {source}",
    save="Save preferences",
    error_timezone="Nothing was saved. Choose a timezone from the list.",
    error_hour="Nothing was saved. Choose an hour from the list.",
    error_too_many="Nothing was saved. A list can have at most {count} lines.",
    error_too_long="Nothing was saved. A line can have at most {count} characters.",
    error_conflict="Nothing was saved, because your preferences changed after you "
    "opened this page: in another window, or by a link in an email. Below is what is "
    "stored now, with the words that you typed. Check them and save again.",
    error_other="Nothing was saved. One of the values is not in its list.",
    error_where="See:",
    name_joiner=", ",
    logged_in_as="Logged in as",
    daily_email="Daily email",
    is_on="On, every day at {hour} ({zone}).",
    is_off="Off. To start it again, sign up with the same address. Your preferences "
    "are kept.",
    change_hour="Change the hour",
    stop="Stop the daily email",
    start_again="Sign up again",
    provider_is_off="Off. Your preferences are kept. To start it again, log in with "
    "your company account and subscribe.",
    provider_start_again="Start it again",
    last_emails="Last emails",
    no_emails="None yet.",
    first_email="None yet. The first comes at {hour} ({zone}).",
    untitled_email="Daily email",
    states={
        "sent": "",
        "skipped": "Not sent: nothing new for you",
        "expired": "Not sent: it would have come too late",
        "cancelled": "Not sent: the daily email was off",
        "failed": "Not sent: our email provider refused it",
        "unknown": "We do not know whether it arrived",
    },
    on_its_way="On its way",
    log_out="Log out",
    log_out_here="Log out here",
    log_out_everywhere="Log out on every device",
    your_data="Your data",
    download="Download everything stored about you (JSON)",
    delete_sure="Delete my account and everything stored about me. This cannot be "
    "undone.",
    delete="Delete the account",
    needs_login="To download your data or delete the account, you need a login of the "
    "last 15 minutes.",
    log_in_again="Log in again",
    delete_unticked="Tick the box to delete the account.",
    deleted_title="Account deleted",
    deleted="Your account and what was stored about you are deleted. An email that was "
    "already on its way may still arrive.",
    signal_titles={
        FeedbackSignal.MORE_LIKE_THIS: "More like this?",
        FeedbackSignal.LESS_LIKE_THIS: "Less like this?",
        FeedbackSignal.MUTE_SOURCE: "Leave this source out?",
    },
    signal_buttons={
        FeedbackSignal.MORE_LIKE_THIS: "More like this",
        FeedbackSignal.LESS_LIKE_THIS: "Less like this",
        FeedbackSignal.MUTE_SOURCE: "Leave it out",
    },
    signal_effects={
        FeedbackSignal.MORE_LIKE_THIS: "Its topics and its source will count for more.",
        FeedbackSignal.LESS_LIKE_THIS: "Its topics and its source will count for less.",
        FeedbackSignal.MUTE_SOURCE: "Nothing more from the source of this story.",
    },
    your_answer="Your answer: {answer}",
    save_answer="Save this answer",
    noted_title="Saved",
    noted_feedback="Your next email takes this into account.",
    noted_more="More on this topic from now on: {topic}.",
    noted_less="Less on this topic from now on: {topic}.",
    noted_length="Length of the email from now on: {style}.",
    see_preferences="See or change your preferences",
    expired_title="Link expired",
    expired="It is from an older email, and nothing was changed. The links in your "
    "latest email work.",
    gone_title="Story not found",
    gone="This story is too old to learn from. Nothing was changed.",
    repeated_title="Already done",
    repeated="You gave this answer before, and it counts once.",
    link_broken_title="This link does not work",
    link_broken="It may be cut off, or belong to an account that no longer gets the "
    "daily email. Nothing was changed.",
    unsubscribe_title="Unsubscribe",
    unsubscribe_lead="The daily email stops. Your preferences are kept in case you "
    "come back.",
    unsubscribe_button="Stop the daily email",
    unsubscribe_ask="The link in every email unsubscribes you without a login. If you "
    "have no email at hand, enter your address and we send you such a link.",
    unsubscribe_sent="If this address gets the daily email, an email with a link to "
    "stop it is on its way.",
    older_link_title="This link belongs to an older subscription",
    older_link="That subscription was deleted, so there was nothing to stop. If the "
    "daily email still comes, enter your address and we send you a new link.",
    unsubscribed_title="Unsubscribed",
    unsubscribed=(
        "The daily email is off. One that is already on its way may still arrive.",
        "By mistake? Sign up again with the same address; your preferences are still "
        "there. To delete the account, log in.",
    ),
    provider_unsubscribed=(
        "The daily email is off. One that is already on its way may still arrive.",
        "By mistake? Log in with your company account and subscribe; your preferences "
        "are still there. You can delete the account there too.",
    ),
    sign_up_again="Sign up again",
    cross_site_title="Request refused",
    cross_site="This request did not come from a page of this site, or the page was "
    "open for too long. Nothing was changed. Open the page again and repeat what you "
    "did.",
    try_later_title="No email can be sent now",
    try_later="So many people are asking for an email that we can send no more this "
    "hour. Please try again in an hour.",
    too_many_title="Too many requests",
    too_many="Your network has sent too many requests this hour. Please try again "
    "later.",
    failed_title="Something went wrong",
    failed="This is our fault and has been recorded. Please try again in a few "
    "minutes.",
    unreadable_title="This form could not be read",
    unreadable="It was too long, or a part of it was missing. Nothing was saved or "
    "sent. Go back, shorten what you typed and try again.",
    not_found_title="Page not found",
    not_found="There is nothing at this address.",
    to_start="Go to the start page",
)

EN = Texts(
    language=ReaderLanguage.EN,
    name="English",
    sections={
        DigestSection.MODELS: "Models and releases",
        DigestSection.RESEARCH: "Research",
        DigestSection.INFRASTRUCTURE: "Infrastructure",
        DigestSection.AGENTS: "Agents and tools",
        DigestSection.BUSINESS: "Business and products",
        DigestSection.POLICY: "Policy and safety",
        DigestSection.OTHER: "Other",
    },
    topics={
        Topic.MODELS: "Model releases",
        Topic.INFERENCE: "Inference and serving",
        Topic.HARDWARE: "Chips and data centres",
        Topic.TRAINING: "Training and fine-tuning",
        Topic.AGENTS: "Agents",
        Topic.TOOLING: "Developer tools",
        Topic.RESEARCH: "Research",
        Topic.OPEN_SOURCE: "Open-source models",
        Topic.POLICY: "Safety and policy",
        Topic.BUSINESS: "Industry and funding",
        Topic.PRODUCTS: "Products and applications",
    },
    questions={
        QuizQuestion.TOPICS: "Which of today's topics do you want more of?",
        QuizQuestion.FEWER_TOPICS: "Which of today's topics do you want less of?",
        QuizQuestion.LENGTH: "How was the length of today's email?",
    },
    lengths={"less": "Too long", "same": "About right", "more": "Too short"},
    digest=_DIGEST,
    account_mail=_ACCOUNT_MAIL,
    pages=_PAGES,
)
