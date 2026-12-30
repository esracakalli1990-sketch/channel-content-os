"""Transformation-toy prompt generation for the Unfoldables Shorts channel.

Each video is produced from a *pair* of prompts, because Google Flow works in
two stages: a text-to-image prompt fixes the closed toy resting in a hand, then
an image-to-video prompt animates the button press and the unfolding.

The wording that survived testing is deliberately kept out of this repository.
It is a working formula and the repository is public, so the skeleton lives in
the ``PROMPT_TEMPLATE`` secret and only the slot names are visible here. There
is no built-in fallback on purpose — a missing secret fails loudly rather than
silently publishing weaker prompts.

The template exposes these slots:

===================  ============================================
``shape``            closed silhouette (dome, oval, sphere, …)
``material``         shell material and finish
``internal_detail``  the gears the opening shell reveals inside
``button``           how the trigger looks, for the still frame
``button_short``     the same trigger, phrased for the video prompt
``creature``         what it unfolds into
``shell_mechanic``   how the shell opens
``emerging_parts``   which parts push out and lock into place
``signature_move``   one short clockwork motion once assembled
===================  ============================================
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from .config_loader import find_project_root
from .providers.base import AIProvider

logger = logging.getLogger(__name__)

HISTORY_FILE = "data/shorts_history.json"

# How many past creatures to keep out of new suggestions.
# How many creature names to keep so the model cannot suggest one again. This
# was 40 while 42 videos had gone out, so the pangolin and the hummingbird
# aged out of memory and came back. At three videos a day this window is about
# three months (1000 since 27 December, when 325 videos had outrun 300); the names cost a few kilobytes of prompt, which is far cheaper
# than a viewer recognising a repeat.
RECENT_MEMORY = 1000

# Exact names are not enough on their own: "stag beetle" in the list never
# stopped "jewel beetle", and five of the first forty-two videos were beetles.
# Every identifying word of a recent creature is banned instead, over a shorter
# window than the exact-name list.
FAMILY_MEMORY = 25

_SLOTS = (
    "shape",
    "material",
    "internal_detail",
    "button",
    "button_short",
    "creature",
    "shell_mechanic",
    "emerging_parts",
    "signature_move",
)

# The closing gesture used when a concept has none: concepts stored before the
# slot existed, or one whose gesture was written with a living animal's verbs.
# Deliberately generic and purely mechanical, so it suits any creature.
FALLBACK_SIGNATURE_MOVE = (
    "its glass eyes light up with a soft glow, and its hinged head plate "
    "pivots once toward the camera and settles back with a crisp click"
)

# Verbs and words that describe a living animal rather than a machine. The
# 27 September test made this rule: "slowly blinks its eyes" and "takes one
# step forward" turned the frogmouth and the salamander into real animals on a
# mechanical body, while the cobra, whose gesture was "its eyes light up red",
# stayed a toy. The instruction forbids them; this catches what slips through.
# Feathers and scales are left off: "its brass tail feathers fan out on their
# pivots" is a machine, and a false alarm would cost a good gesture.
_LIVING = re.compile(
    r"\b(?:blink\w*|breath\w*|walk\w*|comes? to life|alive|living|sniff\w*|"
    r"lick\w*|yawn\w*|chew\w*|skin|flesh|fur|"
    r"(?:takes?|taking) (?:a|one) (?:small |slow |deliberate )*step)\b",
    re.IGNORECASE,
)

_CONCEPT_INSTRUCTIONS = """\
You invent concepts for a series of short videos. Every video shows a small
mechanical toy resting in a palm; a button is pressed and the toy unfolds into
a miniature mechanical creature or machine.

Return ONLY a JSON array of {count} objects, no prose and no code fences. Each
object must have exactly these string fields:
{slots}

Hard rules, in priority order:

1. PLAUSIBLE FOLDING. The closed shape must believably BE the creature's main
   body or shell, so nothing has to appear from nowhere and nothing grows. A
   dome is a turtle's shell; a sphere is an owl's body; a flat oval is a
   ray's body. Never pair a shape with a creature that could not fold
   back into it.
2. MATERIAL MATCHES SUBJECT. Cast iron and copper pipes suit a steam engine;
   antique brass and clockwork suit an owl; transparent resin over glowing
   fibre optics suits something crystalline. The material should explain the
   creature, not fight it.
3. SIMPLE MECHANICS. One shell movement (splits, slides, folds outward) plus
   two or three parts pushing out. Resist elaborate multi-stage descriptions;
   video models lose coherence and the transformation stops looking physical.
4. `shell_mechanic` is a clause continuing "The unfolding process is logical
   and physically consistent." and must end ready for ", revealing the movement
   of internal mechanical components and gears." Example: "The domed shell
   splits along its brass seams and the two halves rotate outward like
   wings".
5. `emerging_parts` is a noun phrase that reads naturally before "physically
   push out into place". Example: "Four folded jointed legs and a small
   hinged head".
6. `button_short` is a short noun phrase for the same button, e.g. "the
   recessed brass button at the centre of the bronze dome".
7. Write every field in English, in plain descriptive prose, with no camera or
   lighting directions — the template already supplies those.
8. GRAMMAR. Every field is a fragment dropped into a sentence, never a sentence
   of its own, and none may end with a full stop. Articles differ per field:
   * `shape` — one to four words, no article, and never the word "shaped"
     since the template appends "-shaped": "dome", "rounded hexagonal puck".
   * `creature` — no article, and never the word "mechanical"; the template
     already says it. Write "barn owl", not "a mechanical barn owl".
   * `button` — KEEP the article, because the template does not supply one:
     "a single recessed brass button ringed by amber light".
   * `button_short` — KEEP "the": "the recessed brass button at the centre".
   * `material` and `internal_detail` — noun phrases, no article needed:
     "aged bronze with dark patina", not "It is made of ceramic."
   * `signature_move` — a clause with its own verb, dropped after "performs
     one short clockwork motion that imitates its species:" and followed by a
     full stop. Start with "its": "its ruby glass eyes light up red and its
     hooded head plate sways once from side to side on its neck pivot".
   * `shell_mechanic` — a complete independent clause with its own subject and
     verb, because the template continues it with ", revealing the movement of
     internal mechanical components and gears". Start with the thing that
     moves: "The domed shell splits along its brass seams". NEVER open
     with "as", "when", "while" or "once" — that leaves the sentence unfinished.
9. MECHANICAL SIGNATURE MOVE. `signature_move` is the one short gesture the
   finished toy makes at the end, imitating its species. The toy is a machine
   and must stay one: write the gesture ONLY with machine verbs — pivots,
   swings on its hinge, lights up, glows, clicks, slides along its rail,
   ratchets, snaps shut, takes a single clockwork step. NEVER use a living
   animal's verbs or textures: blink, breathe, walk, sniff, lick, yawn, come to
   life, alive, skin, fur, feathers, flesh. Video models read those literally
   and turn the toy into a real animal. Keep it to one or two motions; it lasts
   about two seconds. Examples:
   * tawny frogmouth: "its amber glass eyes light up with a soft glow, and its
     hinged brass beak plates swing open wide on their pivot and snap shut
     again with a crisp click"
   * fire salamander: "its jointed steel head pivots toward the camera on its
     neck pin with a small click, and one front leg lifts on its hinge and sets
     down again like a single clockwork step"

Do not reuse any of these creatures: {avoid}

Do not suggest anything whose name contains any of these words, and nothing
that is obviously the same subject under another name — a "miniature steam
locomotive" is the same video as a "steam locomotive engine": {avoid_families}
Reach across the tree of life instead. Reptiles, amphibians, birds, sea
creatures and mammals are what this channel's viewers stay for.

SUBJECT AND LOOK. These rules come from the channel's own numbers (233 videos,
10 November 2026): the share of viewers who keep watching after the first
second decides how far a video travels, and these are what drive it.
* Prefer reptiles and amphibians, birds, sea creatures (fish, molluscs,
  cephalopods, rays, sea turtles) and mammals.
* NEVER an insect, spider, scorpion, crab, shrimp, lobster or any other
  arthropod: twenty-six of them had a median of five thousand views.
* NEVER a modern industrial machine or vehicle: no excavators, bulldozers,
  drones, helicopters, rockets, tractors, cars, jets or wind gauges.
* An antique instrument is welcome now and then (sextant, bellows camera,
  brass telescope, pocket watch, astrolabe, music box): at most one per batch.
* The shell must look warm, dark and old: aged brass, bronze, copper, cast
  iron, dark wood, blackened steel, silver, enamel, leather. NEVER anodized
  metal, aluminium, brass, nickel, chrome, zinc or mother-of-pearl: the
  thirty-seven videos in those cold finishes had a median of six thousand
  views against sixteen thousand for the rest.

These object shapes have been used recently. Pick something structurally
different — five of the last thirteen videos were all a "capsule", which makes
the series look like one object filmed over and over: {avoid_shapes}
"""

# Asked for in the same call, but deliberately NOT part of
# _CONCEPT_INSTRUCTIONS: idea_version() hashes that text to record which
# instructions chose the subject. A Turkish courtesy line chooses nothing, and
# folding it in would change the fingerprint on every past-versus-future
# comparison for no reason.
_TURKISH_INSTRUCTIONS = """\

Additionally, give each concept a "turkish" field: one line of Turkish for the
person who has to film it, who does not read English. It describes THIS
concept's own `creature` and nothing else. Start with the English `creature`
name exactly as written, then its Turkish name, a few plain words saying what
kind of animal or machine it is so they can picture it, then the shape and
material in Turkish. No prompt text, no camera directions. Example for a
short-beaked echidna:

  "short-beaked echidna: Kisa gagali ekidna (Avustralya'da yasayan, dikenli,
  yumurtlayan memeli) — egik parabolik kabuk, eskitilmis bronz ve koyu ceviz
  agaci"

Write it in real Turkish with its proper letters. It is not one of the template
slots and is never used in a prompt.
"""

# Slots dropped into the middle of a sentence; they must not start with a
# capital or an article. The rest begin a sentence and keep their capital.
_MID_SENTENCE = frozenset(
    {
        "shape",
        "material",
        "internal_detail",
        "button",
        "button_short",
        "creature",
        "signature_move",
    }
)

# Only these two follow an article the template already supplies ("a compact,
# {shape}-shaped object", "a miniature mechanical {creature}"). The button
# fields carry their own, so stripping it there would produce "features small,
# ruby button".
_ARTICLE_SUPPLIED = frozenset({"shape", "creature"})

# The template continues shell_mechanic with ", revealing …", so a subordinate
# opener leaves the sentence without a main clause.
_SUBORDINATOR = re.compile(r"^(?:as|when|while|once|after|then)\s+", re.IGNORECASE)
_DETERMINER = re.compile(r"^(?:the|a|an|its|two|three|four|six|eight)\b", re.IGNORECASE)
_ARTICLE = re.compile(r"^(?:a|an|the)\b", re.IGNORECASE)


def _indefinite(text: str) -> str:
    return "an" if text[:1].lower() in "aeiou" else "a"


def _clean_slot(value: object, slot: str) -> str:
    """Reshape a model-written field into the fragment the template expects.

    The instructions ask for fragments, but models drift back into whole
    sentences — which renders as "a compact, A sleek cylinder.-shaped object".
    Normalising here rather than trusting the prompt keeps that out of the
    published wording.
    """
    text = " ".join(str(value).split()).strip()
    text = text.rstrip(" .")  # the template supplies the punctuation
    if not text:
        return text

    if slot == "shell_mechanic":
        text = _SUBORDINATOR.sub("", text)
        if not _DETERMINER.match(text):
            text = f"The {text}"
    elif slot == "button" and not _ARTICLE.match(text):
        # "The toy features small copper rivet" — the template supplies no
        # article here, so a missing one has to be restored.
        text = f"{_indefinite(text)} {text}"
    elif slot == "button_short" and not _ARTICLE.match(text):
        text = f"the {text}"

    if slot in _MID_SENTENCE:
        if slot in _ARTICLE_SUPPLIED:
            text = re.sub(r"^(?:a|an|the)\s+", "", text, flags=re.IGNORECASE)
        if slot == "creature":
            # "mechanical dragonfly" would render as "mechanical mechanical …".
            text = re.sub(r"^mechanical\s+", "", text, flags=re.IGNORECASE)
        # Two leading capital *letters* mean an acronym such as LED or USB;
        # "A small ruby button" must not be mistaken for one.
        lead = text[:2]
        if not (lead.isalpha() and lead.isupper()):
            text = text[0].lower() + text[1:]
    else:
        text = text[0].upper() + text[1:]
    return text


class TemplateMissingError(RuntimeError):
    """Raised when the prompt skeleton has not been provided."""


@dataclass(frozen=True)
class Concept:
    """One video idea, filling every slot in the template."""

    shape: str
    material: str
    internal_detail: str
    button: str
    button_short: str
    creature: str
    shell_mechanic: str
    emerging_parts: str
    # Defaulted for the same reason as the Turkish line, and because concepts
    # stored before this slot existed are still re-rendered by /promptlar.
    # render() substitutes FALLBACK_SIGNATURE_MOVE when it is empty.
    signature_move: str = ""
    # What the person filming is told, in their own language. Defaulted because
    # a missing courtesy line must never cost a video: if the model skips it,
    # the concept is still complete and still ships.
    turkish: str = ""


@dataclass(frozen=True)
class PromptPair:
    """The two prompts Flow needs, plus the concept they came from."""

    concept: Concept
    text_to_image: str
    image_to_video: str


# -----------------------------------------------------------------------
# Template
# -----------------------------------------------------------------------

def load_template() -> tuple[str, str]:
    """Return the (text-to-image, image-to-video) skeletons from the secret.

    The secret holds ``{"t2i": "...", "i2v": "..."}``.
    """
    raw = os.getenv("PROMPT_TEMPLATE", "").strip()
    if not raw:
        raise TemplateMissingError(
            "PROMPT_TEMPLATE is not set. The prompt skeleton is kept in a secret rather "
            "than in this public repository. Add it under Settings > Secrets and "
            "variables > Actions as JSON: {\"t2i\": \"...\", \"i2v\": \"...\"}"
        )
    try:
        data = json.loads(raw)
        return data["t2i"], data["i2v"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise TemplateMissingError(
            f"PROMPT_TEMPLATE is malformed ({exc}). Expected JSON with 't2i' and 'i2v' keys."
        ) from exc


def template_version() -> str:
    """A short fingerprint of the current template wording.

    Template changes are evaluated by comparing videos made before and after
    them, which cannot be done reliably from memory once a few days have
    passed. Recording this against each published video makes the comparison
    exact. It is a hash rather than the text itself so the formula stays out of
    this public repository's data files.
    """
    try:
        t2i, i2v = load_template()
    except TemplateMissingError:
        return "unset"
    return hashlib.sha256(f"{t2i}\x00{i2v}".encode()).hexdigest()[:12]


def idea_version() -> str:
    """A short fingerprint of the instructions that choose the subjects.

    template_version covers only the secret Flow template, so the 24 August
    subject-selection rule went in and came out again without changing a single
    recorded value: the audit table read the same hash on both sides of it and
    the before/after split had to be reconstructed by hand from publish dates.
    Whatever the next edit to these instructions is, it should be readable
    straight off the record.
    """
    return hashlib.sha256(_CONCEPT_INSTRUCTIONS.encode()).hexdigest()[:12]


def render(concept: Concept) -> PromptPair:
    """Fill the template with *concept*.

    Unused slots are tolerated so the secret can be reworded without a code
    change, but a slot the template asks for and the concept lacks is a real
    error and is reported by name.
    """
    t2i_template, i2v_template = load_template()
    values = asdict(concept)
    if not values["signature_move"]:
        values["signature_move"] = FALLBACK_SIGNATURE_MOVE

    def fill(template: str, label: str) -> str:
        try:
            return template.format(**values)
        except KeyError as exc:
            raise RuntimeError(
                f"The {label} template references unknown slot {exc}. "
                f"Available slots: {', '.join(_SLOTS)}"
            ) from exc

    return PromptPair(
        concept=concept,
        text_to_image=fill(t2i_template, "text-to-image"),
        image_to_video=fill(i2v_template, "image-to-video"),
    )


# -----------------------------------------------------------------------
# History
# -----------------------------------------------------------------------

def _history_path(root: Path | None = None) -> Path:
    return (root or find_project_root()) / HISTORY_FILE


def load_used_creatures(root: Path | None = None) -> list[str]:
    """Return previously suggested creatures, so ideas stay fresh."""
    path = _history_path(root)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [str(item) for item in data.get("creatures", [])]
    except (json.JSONDecodeError, AttributeError, TypeError) as exc:
        logger.warning("Unreadable history at %s (%s) — treating as empty", path, exc)
        return []


def load_used_shapes(root: Path | None = None) -> list[str]:
    """Return the object shapes used recently.

    Absent from histories written before shapes were tracked, which reads as
    "nothing to avoid" rather than an error.
    """
    path = _history_path(root)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [str(item) for item in data.get("shapes", [])]
    except (json.JSONDecodeError, AttributeError, TypeError) as exc:
        logger.warning("Unreadable history at %s (%s) — treating as empty", path, exc)
        return []


def _recent_unique(existing: list[str], added: list[str]) -> list[str]:
    """Merge, drop repeats keeping the newest, and trim to the memory window."""
    deduped: list[str] = []
    seen: set[str] = set()
    for value in reversed(existing + [a.strip() for a in added if a.strip()]):
        key = value.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(value)
    return list(reversed(deduped))[-RECENT_MEMORY:]


def remember_creatures(
    creatures: list[str],
    root: Path | None = None,
    shapes: list[str] | None = None,
) -> Path:
    """Append *creatures* and *shapes* to the history, keeping recent ones."""
    path = _history_path(root)
    payload = {
        "creatures": _recent_unique(load_used_creatures(root), creatures),
        "shapes": _recent_unique(load_used_shapes(root), shapes or []),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


# -----------------------------------------------------------------------
# Concept generation
# -----------------------------------------------------------------------

def _strip_code_fence(text: str) -> str:
    """Remove a ```json ... ``` wrapper if the model added one."""
    fenced = re.match(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", text, re.DOTALL)
    return fenced.group(1) if fenced else text.strip()


class ConceptParseError(RuntimeError):
    """The model's answer could not be read as concepts at all."""


def parse_concepts(raw: str) -> list[Concept]:
    """Parse the model's JSON array into concepts, ignoring extra fields.

    An incomplete concept is skipped rather than failing the batch: on
    12 November the fallback model left one field out and the whole night's
    run failed, though the other concepts were usable.
    """
    try:
        # strict=False: the fallback model sometimes breaks a long field with a
        # raw newline, which failed the whole night on 10 November.
        data = json.loads(_strip_code_fence(raw), strict=False)
    except json.JSONDecodeError as exc:
        raise ConceptParseError(f"Concept response was not valid JSON: {exc}") from exc

    if not isinstance(data, list):
        raise ConceptParseError(f"Expected a JSON array of concepts, got {type(data).__name__}.")

    concepts: list[Concept] = []
    for index, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            logger.warning("Skipped concept %d: not an object", index)
            continue
        cleaned = {slot: _clean_slot(item.get(slot, ""), slot) for slot in _SLOTS}
        # A missing or living gesture never costs the video: render() puts the
        # mechanical fallback in its place.
        move = cleaned["signature_move"]
        if move and _LIVING.search(move):
            logger.warning("Dropped a living-animal gesture for %r: %r", cleaned["creature"], move)
            cleaned["signature_move"] = ""
        missing = [slot for slot, value in cleaned.items() if not value and slot != "signature_move"]
        if missing:
            logger.warning("Skipped concept %d (%r): missing %s", index, cleaned["creature"], ", ".join(missing))
            continue
        # Not run through _clean_slot: that strips articles and capitals to fit
        # an English sentence, which would mangle a Turkish line that is not
        # going into a sentence at all.
        cleaned["turkish"] = _checked_turkish(str(item.get("turkish", "")), cleaned["creature"])
        concepts.append(Concept(**cleaned))
    return concepts


def _checked_turkish(line: str, creature: str) -> str:
    """The Turkish line, or nothing if it describes a different subject.

    1 November: the mule deer arrived described as "Karakulak (vahsi kedi)",
    a caracal -- the model had crossed two concepts. The video was right and
    only the courtesy line was wrong, but it is the line the operator reads.
    The line is asked to open with the English name, so a line that does not
    mention it is dropped: the English title in the message is still there,
    and no description beats the wrong one.
    """
    line = " ".join(line.split())
    if not line:
        return ""
    if creature.lower() not in line.lower():
        logger.warning("Dropped a Turkish line that does not name %r: %r", creature, line)
        return ""
    return line


# Words that describe a creature without identifying it. Banning on these
# would block "brown bear" because "brown pelican" exists, so they are ignored
# when deciding whether two names are the same subject.
_MODIFIERS = frozenset({
    "miniature", "mini", "tiny", "small", "giant", "great", "greater", "lesser",
    "common", "european", "american", "african", "asian", "northern", "southern",
    "eastern", "western", "desert", "forest", "sea", "deep", "land", "water",
    "long", "short", "spotted", "striped", "banded", "crested", "horned",
    "hooded", "masked", "royal", "imperial", "golden", "silver", "bronze",
    "brown", "black", "white", "red", "blue", "green", "grey", "gray", "pale",
    "dwarf", "pygmy", "true", "wild", "old", "young", "baby",
})


def significant_words(creature: str) -> set[str]:
    """The words that actually identify a creature.

    Two names naming the same subject share one of these. Comparing only the
    last word was not enough: "steam locomotive engine" and "miniature steam
    locomotive" have different last words and a second locomotive went into
    the pool, and "mantis shrimp" did not block a plain "mantis" either.
    """
    words = {w.lower() for w in re.findall(r"[a-zA-Z]+", creature)}
    meaningful = words - _MODIFIERS
    # An all-modifier name ("the great white") is better compared on every
    # word than treated as matching nothing.
    return meaningful or words


def family_words(creatures: list[str]) -> list[str]:
    """Every identifying word used recently, in order of first appearance."""
    seen: list[str] = []
    for name in creatures:
        for word in sorted(significant_words(name)):
            if word not in seen:
                seen.append(word)
    return seen


def _same_subject(creature: str, used: list[str]) -> str | None:
    """The used name that *creature* only renames, if there is one.

    The family-word ban covers the last FAMILY_MEMORY videos, so an older
    subject came back under a longer or shorter name: "octopus" went out on
    11 October and "common octopus" on the 22nd, "badger" on 18 October and
    "eurasian badger" on the 28th. One name's identifying words containing
    the other's means the same animal or machine, over the whole memory.
    """
    words = significant_words(creature)
    for name in used:
        past = significant_words(name)
        if past and (past <= words or words <= past):
            return name
    return None


def _is_repeat(
    creature: str, avoid: set[str], words: set[str], used: list[str] | None = None
) -> bool:
    """Whether *creature* names something already used.

    A shared identifying word is enough: the two locomotives differed only in
    the noun they ended on, which the eye reads as the same video twice.
    """
    if creature.strip().lower() in avoid:
        return True
    if significant_words(creature) & words:
        return True
    return bool(used) and _same_subject(creature, used) is not None


# The instruction alone is not trusted, as with repeats. These lists are the
# 10 November rules from the channel's Studio export: arthropods and modern
# industrial machines had the lowest view counts, and cold, modern-looking
# finishes did badly whatever the subject. Only the head noun of the name is
# checked (English puts it last), so a "spider monkey" or a "bee hummingbird"
# still passes while a "scarab beetle" does not.
_ARTHROPOD_NOUNS = frozenset({
    "insect", "bug", "beetle", "weevil", "ladybird", "ladybug", "firefly",
    "ant", "termite", "bee", "bumblebee", "wasp", "hornet", "fly", "dragonfly",
    "damselfly", "mosquito", "moth", "butterfly", "caterpillar", "mantis",
    "cricket", "grasshopper", "locust", "katydid", "cicada", "earwig", "flea",
    "louse", "aphid", "spider", "tarantula", "scorpion", "tick", "mite",
    "harvestman", "centipede", "millipede", "crab", "lobster", "crayfish",
    "shrimp", "prawn", "krill", "barnacle", "isopod", "woodlouse", "trilobite",
    "silverfish", "stonefly", "mayfly", "lacewing", "cockroach", "roach",
})
_MODERN_MACHINE_NOUNS = frozenset({
    "excavator", "bulldozer", "digger", "forklift", "drone", "quadcopter",
    "helicopter", "rocket", "tractor", "truck", "lorry", "car", "motorcycle",
    "motorbike", "scooter", "jet", "airplane", "aeroplane", "airliner",
    "satellite", "robot", "turbine", "anemometer", "snowmobile", "harvester",
})
_COLD_FINISH = re.compile(
    r"\b(?:anodi[sz]ed|alumin(?:i)?um|duralumin|titanium|nickel|chrom(?:e|ed|ium)|zinc|"
    r"mother[- ]of[- ]pearl|nacre)\b",
    re.IGNORECASE,
)


def _head_noun(creature: str) -> str:
    words = re.findall(r"[a-z]+(?:-[a-z]+)*", creature.lower())
    if not words:
        return ""
    head = words[-1]
    # Plurals: "army ants", "fireflies".
    for plural, singular in (("flies", "fly"), ("ies", "y"), ("s", "")):
        if head.endswith(plural) and head[: -len(plural)] + singular in (
            _ARTHROPOD_NOUNS | _MODERN_MACHINE_NOUNS
        ):
            return head[: -len(plural)] + singular
    return head


def _off_brief(concept: Concept) -> str | None:
    """Why *concept* breaks the subject-and-look rules, or None if it does not."""
    head = _head_noun(concept.creature)
    if head in _ARTHROPOD_NOUNS:
        return "arthropod"
    if head in _MODERN_MACHINE_NOUNS:
        return "modern machine"
    # Only what the viewer sees in the first second: the closed shell and its
    # button. The gears revealed later may be any metal.
    seen = " ".join((concept.shape, concept.material, concept.button, concept.button_short))
    if _COLD_FINISH.search(seen):
        return "cold finish"
    return None


def generate_concepts(
    provider: AIProvider,
    *,
    count: int = 3,
    avoid: list[str] | None = None,
    avoid_shapes: list[str] | None = None,
) -> list[Concept]:
    """Ask the provider for *count* fresh concepts.

    Creatures were already kept distinct, but nothing watched the objects, and
    the model settled on capsules. The shape is what a viewer sees for the
    first second of the video, so its variety matters as much as the creature's.
    """
    avoid_list = avoid or []
    shape_list = avoid_shapes or []
    banned_names = {name.strip().lower() for name in avoid_list}
    banned_families = set(family_words(avoid_list[-FAMILY_MEMORY:]))


    def ask(wanted: int, extra_names: list[str]) -> list[Concept]:
        names = avoid_list + extra_names
        instructions = _CONCEPT_INSTRUCTIONS.format(
            count=wanted,
            slots="\n".join(f"  - {slot}" for slot in _SLOTS),
            avoid=", ".join(names) if names else "(none yet)",
            avoid_families=", ".join(sorted(banned_families)) if banned_families else "(none yet)",
            avoid_shapes=", ".join(shape_list) if shape_list else "(none yet)",
        ) + _TURKISH_INSTRUCTIONS
        return parse_concepts(provider.generate(f"Invent {wanted} new concepts.", system_prompt=instructions))

    kept: list[Concept] = []
    rejected: list[str] = []
    # The instruction alone is not trusted. Asking the model not to repeat a
    # hook was not enough either, and this list is far longer than a hook.
    #
    # Each round asks for more than is missing, and there are three rounds:
    # with only two rounds and an exact ask, rejections left holes and three
    # nights running delivered one or two ideas instead of three.
    #
    # Five rounds since 11 November: with the subject narrowed to animals the
    # fallback model kept offering ones already used (eleven repeats in three
    # rounds) and the night delivered one idea instead of two.
    for attempt in range(5):
        wanted = count - len(kept)
        if wanted <= 0:
            break
        try:
            offered = ask(wanted + 2, rejected)
        except ConceptParseError as exc:
            # An unreadable answer costs one round, not the night.
            logger.warning("Round %d unreadable: %s", attempt + 1, exc)
            continue
        for concept in offered:
            if _is_repeat(concept.creature, banned_names, banned_families, avoid_list):
                rejected.append(concept.creature)
                logger.warning("Rejected repeat concept %r", concept.creature)
                continue
            reason = _off_brief(concept)
            if reason:
                rejected.append(concept.creature)
                logger.warning("Rejected %s concept %r", reason, concept.creature)
                continue
            kept.append(concept)
            banned_names.add(concept.creature.strip().lower())
            banned_families.update(significant_words(concept.creature))

    if not kept:
        # Repeats used to be accepted here ("better a repeat than a silent
        # day"), which is how the marine iguana reached the channel a fifth
        # time on 29 December. The caller now fills a shortfall from ideas
        # sent earlier but never filmed, so nothing is let through.
        logger.warning("Every suggestion repeated something; none kept")

    logger.info("Generated %d concept(s): %s", len(kept), ", ".join(c.creature for c in kept))
    return kept[:count]


def generate_prompt_pairs(
    provider: AIProvider,
    *,
    count: int = 3,
    root: Path | None = None,
    remember: bool = True,
) -> list[PromptPair]:
    """Generate concepts and render them, skipping recent creatures and shapes."""
    concepts = generate_concepts(
        provider,
        count=count,
        avoid=load_used_creatures(root),
        avoid_shapes=load_used_shapes(root),
    )
    pairs = [render(concept) for concept in concepts]
    if remember:
        remember_creatures(
            [c.creature for c in concepts], root, shapes=[c.shape for c in concepts]
        )
    return pairs
