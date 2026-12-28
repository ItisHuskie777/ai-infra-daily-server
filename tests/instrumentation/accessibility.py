"""Checks of a composed email against QR4, on the HTML itself.

An email client is not a browser: there is no script and often no style sheet, so
what the reader sees is what the inline styles say. That makes the email one of the
few pages whose colours can be computed without rendering it. The HTML is parsed
with the standard library into a tree; the colour and the background of a text are
the nearest declared ones on the way up from it, and the contrast of the two is
the WCAG 2.1 ratio of their relative luminances.

Each check returns the problems it found as text, as the invariant checks do.

Limits, stated so that a pass is not read as more than it is. Colours are the six-
and three-digit hex forms, which is all the template uses; any other form is an
error here and not a pass. A `<style>` block is read for selectors made of tags,
classes and attributes, for custom properties of `:root` and for the rules of the dark
scheme, which are applied when a page is asked for in it. Rules with another
pseudo-class or another media query are passed over. Images as backgrounds, opacity and
colours a client changes by itself are not modelled. The language check knows Chinese
from English and nothing else."""

import itertools
import re
from collections import Counter
from dataclasses import dataclass
from dataclasses import field
from html.parser import HTMLParser

from app.models import Language
from app.sources import normalise

AA_NORMAL_TEXT = 4.5
# What a client shows when nothing is declared.
DEFAULT_TEXT = "#000000"
DEFAULT_BACKGROUND = "#ffffff"

_HEX = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_MEDIA = re.compile(r"@media([^{]*)\{((?:[^{}]*\{[^{}]*\})*)[^{}]*\}")
_DARK = "prefers-color-scheme: dark"
_VARIABLE = re.compile(r"var\((--[\w-]+)\)")
_SIMPLE = re.compile(r"\.[\w-]+|\[[^\]]+\]|[a-zA-Z][a-zA-Z0-9]*")
_IMPORTANT = "!important"
# These leave the question to the element around.
_PASSED_ON = frozenset({"inherit", "transparent", "currentcolor"})
_VOID = frozenset({"meta", "br", "img", "hr", "link", "input"})
_UNSEEN = frozenset({"head", "title", "style", "script"})
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_VAGUE = frozenset({"click here", "here", "link", "this link", "read more", "more"})
_URL = re.compile(r"^(https?://|www\.)\S+$", re.IGNORECASE)
_MAIL_ADDRESS = re.compile(r"\S+@\S+")
_HAN = re.compile(r"[\u4e00-\u9fff]")
# Fewer letters than this say too little about the language of a text.
_LETTERS_NEEDED = 4
# An address in the text part ends at white space.
_ADDRESS = re.compile(r"https?://\S+")
_LETTER = re.compile(r"[A-Za-z一-鿿]")


def channels(colour: str) -> tuple[int, int, int]:
    """`#rgb` or `#rrggbb` as three numbers from 0 to 255."""

    matched = _HEX.match(colour.strip())

    if matched is None:
        raise ValueError(f"not a hex colour: {colour!r}")

    digits = matched.group(1)

    if len(digits) == 3:
        digits = "".join(digit * 2 for digit in digits)

    return int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16)


def _linear(channel: int) -> float:
    value = channel / 255

    return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4


def relative_luminance(colour: str) -> float:
    """WCAG 2.1, "relative luminance": 0 for black, 1 for white."""

    red, green, blue = (_linear(channel) for channel in channels(colour))

    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(first: str, second: str) -> float:
    """WCAG 2.1, "contrast ratio": from 1 (the same colour) to 21 (black on white)."""

    lighter, darker = sorted(
        (relative_luminance(first), relative_luminance(second)), reverse=True
    )

    return (lighter + 0.05) / (darker + 0.05)


def declarations(style: str) -> dict[str, str]:
    """`a:b;c:d` as a mapping; a later declaration of a property replaces an earlier."""

    found: dict[str, str] = {}

    for declaration in style.split(";"):
        name, separator, value = declaration.partition(":")

        if separator != "":
            found[name.strip().lower()] = value.strip()

    return found


@dataclass(eq=False)
class Node:
    tag: str
    attributes: dict[str, str]
    parent: Node | None = None
    children: list[Node | str] = field(default_factory=list)

    @property
    def text(self) -> str:
        """All text under the node, with runs of white space as one space."""

        parts = [
            child if isinstance(child, str) else child.text for child in self.children
        ]

        return " ".join(" ".join(parts).split())

    def walk(self) -> list[Node]:
        found = [self]

        for child in self.children:
            if isinstance(child, Node):
                found.extend(child.walk())

        return found

    def ancestors(self) -> list[Node]:
        """The node itself first, the root last."""

        found: list[Node] = []
        node: Node | None = self

        while node is not None:
            found.append(node)
            node = node.parent

        return found


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#document", {})
        self._open = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(tag, {name: value or "" for name, value in attrs}, self._open)
        self._open.children.append(node)

        if tag not in _VOID:
            self._open = node

    def handle_endtag(self, tag: str) -> None:
        for node in self._open.ancestors():
            if node.tag == tag and node.parent is not None:
                self._open = node.parent

                return

    def handle_data(self, data: str) -> None:
        self._open.children.append(data)


@dataclass(frozen=True)
class Rule:
    # From the outermost element to the one that the rule is for.
    steps: tuple[tuple[str, ...], ...]
    declared: dict[str, str]

    @property
    def weight(self) -> tuple[int, int]:
        parts = [part for step in self.steps for part in step]
        strong = sum(part[0] in ".[" for part in parts)

        return strong, len(parts) - strong

    def is_for(self, node: Node) -> bool:
        if not _is_like(node, self.steps[-1]):
            return False

        around = iter(node.ancestors()[1:])

        return all(
            any(_is_like(ancestor, step) for ancestor in around)
            for step in reversed(self.steps[:-1])
        )


def _is_like(node: Node, step: tuple[str, ...]) -> bool:
    for part in step:
        if part[0] == ".":
            matches = part[1:] in node.attributes.get("class", "").split()
        elif part[0] == "[":
            name, separator, value = part[1:-1].partition("=")
            given = node.attributes.get(name)
            matches = given is not None and separator in {"", "="}
            matches = matches and (separator == "" or given == value.strip("\"'"))
        else:
            matches = node.tag == part.lower()

        if not matches:
            return False

    return True


def _rules(css: str) -> list[Rule]:
    """`a > b` is read as `a b`, which is enough for these templates."""

    found: list[Rule] = []

    for selectors, body in _RULE.findall(css):
        for selector in selectors.split(","):
            steps = selector.replace(">", " ").split()
            parsed = [tuple(_SIMPLE.findall(step)) for step in steps]

            if steps and all(
                "".join(parts) == step
                for parts, step in zip(parsed, steps, strict=True)
            ):
                found.append(Rule(tuple(parsed), declarations(body)))

    return found


class Page:
    """A parsed page with what its tags and its style blocks declare, in the light or
    in the dark scheme."""

    def __init__(self, html: str, *, is_dark: bool = False) -> None:
        builder = _TreeBuilder()
        builder.feed(html)
        builder.close()
        self.root = builder.root
        self.nodes = self.root.walk()
        css = " ".join(node.text for node in self.nodes if node.tag == "style")
        self.has_dark = _DARK in css

        plain = _MEDIA.sub(
            lambda media: media[2] if is_dark and _DARK in media[1] else "", css
        )

        self._rules = _rules(plain)
        self._variables: dict[str, str] = {}

        for selectors, body in _RULE.findall(plain):
            if selectors.strip() == ":root":
                self._variables.update(declarations(body))

    def declared(self, node: Node) -> dict[str, str]:
        """What the rules for the element say, the inline style after them, and what is
        marked as important last."""

        matching = sorted(
            (rule for rule in self._rules if rule.is_for(node)),
            key=lambda rule: rule.weight,
        )

        layers = [
            *(rule.declared for rule in matching),
            declarations(node.attributes.get("style", "")),
        ]

        plain: dict[str, str] = {}
        important: dict[str, str] = {}

        for layer in layers:
            for name, value in layer.items():
                if value.endswith(_IMPORTANT):
                    important[name] = value.removesuffix(_IMPORTANT).strip()
                else:
                    plain[name] = value

        return {
            name: _VARIABLE.sub(
                lambda match: self._variables.get(match[1], match[0]), value
            )
            for name, value in {**plain, **important}.items()
        }

    def text_colour(self, node: Node) -> str:
        for ancestor in node.ancestors():
            colour = self.declared(ancestor).get("color")

            if colour is not None and colour not in _PASSED_ON:
                return colour

        return DEFAULT_TEXT

    def background(self, node: Node) -> str:
        for ancestor in node.ancestors():
            declared = self.declared(ancestor)
            colour = declared.get("background-color", declared.get("background"))

            if colour is not None and colour not in _PASSED_ON:
                return colour

        return DEFAULT_BACKGROUND

    def language(self, node: Node) -> str | None:
        for ancestor in node.ancestors():
            if "lang" in ancestor.attributes:
                return ancestor.attributes["lang"]

        return None

    def seen(self, node: Node) -> bool:
        return not any(ancestor.tag in _UNSEEN for ancestor in node.ancestors())

    def texts(self) -> list[tuple[Node, str]]:
        """Every piece of text a reader sees, with the element that holds it."""

        return [
            (node, " ".join(child.split()))
            for node in self.nodes
            if self.seen(node)
            for child in node.children
            if isinstance(child, str) and child.strip() != ""
        ]

    def headings(self) -> list[Node]:
        return [node for node in self.nodes if node.tag in _HEADINGS]

    def links(self) -> list[Node]:
        return [node for node in self.nodes if node.tag == "a"]


def contrast_pairs(page: Page) -> dict[tuple[str, str], float]:
    """Each pair of text colour and background the email shows, with its ratio."""

    return {
        (colour, background): contrast_ratio(colour, background)
        for node, _text in page.texts()
        for colour, background in [(page.text_colour(node), page.background(node))]
    }


def low_contrast(page: Page, minimum: float = AA_NORMAL_TEXT) -> list[str]:
    return sorted(
        {
            f"<{node.tag}> {text[:40]!r}: {colour} on {background} is "
            f"{contrast_ratio(colour, background):.2f} to 1"
            for node, text in page.texts()
            for colour, background in [(page.text_colour(node), page.background(node))]
            if contrast_ratio(colour, background) < minimum
        }
    )


def images_without_alternative(page: Page) -> list[str]:
    """An image needs an `alt`. An empty one is an answer too: it says the image is
    decoration, and then the image must not be the only content of a link."""

    problems: list[str] = []

    for node in page.nodes:
        if node.tag != "img":
            continue

        source = node.attributes.get("src", "")

        if "alt" not in node.attributes:
            problems.append(f"image {source} has no alt attribute")
        elif node.attributes["alt"].strip() == "" and any(
            ancestor.tag == "a" and ancestor.text == "" for ancestor in node.ancestors()
        ):
            problems.append(f"image {source} is the whole of a link and has no text")

    return problems


def unclear_links(page: Page) -> list[str]:
    problems: list[str] = []

    for link in page.links():
        text = link.text
        target = link.attributes.get("href", "")

        if target.strip() == "":
            problems.append(f"link {text!r} has no target")
        elif text == "" and not any(
            node.tag == "img" and node.attributes.get("alt", "").strip() != ""
            for node in link.walk()
        ):
            problems.append(f"link to {target} has no text")
        elif _URL.match(text) is not None:
            problems.append(f"link text is a bare address: {text}")
        elif text.lower().strip(" .!") in _VAGUE:
            problems.append(f"link text says nothing about its target: {text!r}")

    return problems


def heading_problems(page: Page) -> list[str]:
    """One `h1`, first; no level more than one below the heading before it; no
    heading without text."""

    levels = [(int(node.tag[1]), node.text) for node in page.headings()]

    problems = [
        f"heading {index + 1} is empty"
        for index, (_, text) in enumerate(levels)
        if text == ""
    ]

    if [level for level, _ in levels].count(1) != 1 or levels[0][0] != 1:
        problems.append("the email does not start with its one h1")

    problems.extend(
        f"h{after} {text!r} follows an h{before}"
        for (before, _), (after, text) in itertools.pairwise(levels)
        if after > before + 1
    )

    return problems


def language_problems(page: Page) -> list[str]:
    """Every text is inside an element that declares a language, and a text long
    enough to tell is in the language declared for it. A screen reader picks its
    voice from the declaration, and English read by a Chinese voice is noise."""

    problems: list[str] = []

    for node, text in page.texts():
        declared = page.language(node)

        if declared is None:
            problems.append(f"no language is declared for {text[:40]!r}")

            continue

        # An address is in no language, and Chinese writes foreign names as they are.
        if len(_LETTER.findall(_MAIL_ADDRESS.sub("", text))) < _LETTERS_NEEDED or (
            declared == Language.ZH and _HAN.search(text) is not None
        ):
            continue

        written = normalise.detect_language(text)

        if written is not Language.OTHER and written.value != declared:
            problems.append(
                f"{text[:40]!r} is {written.value} inside lang={declared!r}"
            )

    return problems


def text_part_problems(page: Page, text_part: str) -> list[str]:
    """The plain-text part says what the HTML part says to a reader who cannot or
    will not render HTML: every heading is a line of it and every link target is in
    it, once for each time the HTML links to it."""

    lines = [" ".join(line.split()) for line in text_part.splitlines()]

    problems = [
        f"heading {heading.text!r} is not a line of the text part"
        for heading in page.headings()
        if heading.text not in lines
    ]

    in_html = Counter(link.attributes.get("href", "") for link in page.links())
    in_text = Counter(_ADDRESS.findall(text_part))

    problems.extend(
        f"link target {target} is in the text part {in_text[target]} times, "
        f"in the HTML part {in_html[target]}"
        for target in sorted({*in_html, *in_text})
        if in_text[target] != in_html[target]
    )

    if re.search(r"</?[a-zA-Z][^>]*>", text_part) is not None:
        problems.append("the text part contains markup")

    return problems


def problems(html: str) -> list[str]:
    """Every check that needs the HTML part alone."""

    page = Page(html)
    dark = low_contrast(Page(html, is_dark=True)) if page.has_dark else []

    return [
        *low_contrast(page),
        *(f"in the dark scheme: {problem}" for problem in dark),
        *images_without_alternative(page),
        *unclear_links(page),
        *heading_problems(page),
        *language_problems(page),
    ]
