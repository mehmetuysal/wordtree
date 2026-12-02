"""OpenAI-backed helpers for the level designer.

Everything the app needs from OpenAI goes through this module so the rest of
the code never touches the SDK directly. Without OPENAI_API_KEY configured the
functions raise AIUnavailable and the UI degrades gracefully.
"""

import json
import os
import re
import time
from statistics import median

from flask import current_app

# Trimmed from the approved levels in data/approved_levels.xlsx. They show the
# house style better than any rule: uneven branches, mixed link types, concrete
# leaves under abstract themes, and short phrases where that's the natural name.
STYLE_EXAMPLES = """\
STORES
  PHARMACY
    MEDICINE
    BANDAGE
    VITAMIN
  FURNITURE STORE
    SOFA
    CLOSET
  BOOKSTORE
    MAGAZINE
    NOVEL
    COMIC

LUCK
  GOOD LUCK
    FOUR-LEAF CLOVER
    HORSESHOE
    LUCKY NUMBER
      SEVEN
  BAD LUCK
    BLACK CAT
    BROKEN MIRROR
    FRIDAY THE 13TH
  CHANCE GAMES
    LOTTERY
      TICKET
      DRAW
    DICE
      ROLL
        SNAKE EYES
    COIN FLIP
      HEADS
      TAILS

EMOTIONS
  SADNESS
    CRYING
      TEARS
        TISSUE
    FUNERAL
      CASKET
      HEARSE
  FEAR
    NIGHTMARE
    SPIDER
    HAUNTED HOUSE
  SURPRISE
    RAISED EYEBROWS
    PLOT TWIST

PAIRS
  OPPOSITES
    HOT
      COLD
    DAY
      NIGHT
  MATCHING OBJECTS
    LOCK
      KEY
    NEEDLE
      THREAD
  PEOPLE
    BRIDE
      GROOM
    DOCTOR
      PATIENT

FLOW
  WATER
    RIVERS
      AMAZON
      NILE
  TRAFFIC
    CONGESTION
      GRIDLOCK
    TUNNEL
  CASH
    INCOME
      SALARY
    BILLS"""

SYSTEM_PROMPT = (
    "You design levels for a word association puzzle game called Word Tree. "
    "A level is a tree. The root is the level's theme; its children are the main "
    "branches of that theme, and every word below them belongs to its own parent. "
    "A child can be a kind of its parent (FRUIT > APPLE), an example or a part "
    "(BOOKSTORE > NOVEL, DICE > ROLL), the thing it's famous for or a symbol of it "
    "(BAD LUCK > BLACK CAT), what you see at that scene (FUNERAL > HEARSE), or its "
    "natural partner (LOCK > KEY, HOT > COLD). Abstract themes and branches always "
    "come down to concrete, picturable words at the leaves. "
    "Branches are uneven on purpose: some words have one child, some five or six, "
    "and many have none — leaves sit at different depths. "
    "Words are UPPERCASE English. Prefer a single word, but use a short phrase of "
    "two or three words when that is the thing's natural name (ICE CREAM, "
    "FOUR-LEAF CLOVER, HAUNTED HOUSE); never glue words together. A child must not "
    "repeat its parent's word (not RUNWAY > RUNWAY LIGHTS) — that gives the answer "
    "away. Proper nouns — "
    "places, famous people, characters, well-known brands — are fine when the "
    "theme calls for them. Everything must be something a casual adult player "
    "recognises instantly: no jargon, abbreviations or codes.\n\n"
    "Approved levels, for style:\n" + STYLE_EXAMPLES
)

# The player has to place hidden words back into the tree, so a word that would
# also fit under a different parent makes the puzzle unsolvable. Every prompt
# repeats this; _blank_duplicates() then enforces the exact-duplicate half of it.
UNIQUE_RULE = (
    "Uniqueness is critical: the player has to place each word back into the "
    "tree, so a word may appear only once in the whole level, and each word "
    "must belong to exactly one parent. Never pick a word that would also be a "
    "sensible child of another word in this level — if a word fits two parents "
    "or two branches, choose a different, more specific word."
)

# Reusing a word from the approved levels is fine; reproducing one of their
# branches is not. generate_tree and regenerate_branch send every approved
# level along and _copied_branches() checks the answer against them.
COPY_RULE = (
    "Words from the approved levels may be reused, but never reproduce one of their "
    "branches: when a word appears there with children, give it a clearly different "
    "set of children here (COFFEE can come back, COFFEE > ESPRESSO, LATTE, MOCHA cannot)."
)
# Sending every approved level stops scaling at a few hundred (190 levels are
# ~35k tokens, the old 400k-char budget ran out around 450). Each call now gets
# a fixed-size selection instead, whatever the size of the workbook:
#   stable prefix (prompt-cached): SYSTEM_PROMPT + data/style_guide.md + CANON_SIZE
#     levels spread evenly over the game
#   per call: the NEAREST_SIZE levels closest to the level's number, up to
#     RELATED_SIZE levels using the request's words, and the approved branches
#     of those words (at most RELATED_BRANCHES lines)
# The copy check (_copied_branches) still compares against every approved level.
CANON_SIZE = 30
NEAREST_SIZE = 12
RELATED_SIZE = 6
RELATED_BRANCHES = 40
# hard cap on the whole reference block, in case levels grow far beyond today's
REFERENCE_CHAR_BUDGET = 120_000

MAX_DEPTH = 6
# Past this the tree doesn't fit on screen and the model can't keep that many
# words unambiguous. Approved levels run 15 words early on, 50-60 later.
MAX_GENERATED_WORDS = 80

# One model for everything, no picker. Luna is the cheap tier of the current
# generation: $0.20 / $1.20 per 1M tokens, roughly $0.0006 per tree edit, and it
# answered in ~3s on every test run. gpt-4o-mini is about $0.0002 cheaper per
# edit but handed back 6 words of a 19-word tree once, which is not a trade
# worth making. Override with OPENAI_MODEL if you disagree.
DEFAULT_MODEL = "gpt-5.6-luna"

# Anything a request may ask for. GPT-5.6: sol is the flagship but times out on
# this workload far more often than it answers; terra is the balanced tier.
KNOWN_MODELS = (
    "gpt-5.6-luna", "gpt-5.6-terra", "gpt-5.6-sol",
    "gpt-5.5", "gpt-5.4", "gpt-4o-mini",
)


def active_model():
    configured = (current_app.config.get("OPENAI_MODEL") or "").strip()
    return configured or DEFAULT_MODEL


def _pick_model(requested):
    """Callers may name a model, but only one we know about."""
    if requested and requested in KNOWN_MODELS:
        return requested
    return active_model()


def _tree_schema(depth):
    """A strict json_schema for a tree at most `depth` levels deep."""
    schema = {
        "type": "object",
        "properties": {"word": {"type": "string"}},
        "required": ["word"],
        "additionalProperties": False,
    }
    if depth > 1:
        schema["properties"]["children"] = {"type": "array", "items": _tree_schema(depth - 1)}
        schema["required"].append("children")
    return schema


def _clean_word(word):
    """An uppercase word or short phrase: LIGHT_TRUCK -> LIGHT TRUCK, stray marks dropped."""
    word = re.sub(r"[_\s]+", " ", word or "")
    word = re.sub(r"[^A-Za-z0-9 '&\-]", "", word)
    return re.sub(r"\s+", " ", word).strip(" -'").upper()


def _blank_duplicates(node, taken):
    """Empty every word already in `taken` (case-insensitive) and collect them.

    `taken` is updated with the words that survive, so a word repeated twice
    inside the answer itself is caught too. Returns the rejected words.
    """
    rejected = []
    word = node.get("word") or ""
    if word:
        if word.upper() in taken:
            node["word"] = ""
            rejected.append(word.upper())
        else:
            taken.add(word.upper())
    for child in node.get("children") or []:
        rejected += _blank_duplicates(child, taken)
    return rejected


_references = {"key": None, "levels": []}


def reference_levels():
    """[(number, name, tree)] from the approved-levels workbook, parsed once per
    file version. Tabs without a number continue after the highest one, the same
    way `flask import-xlsx` numbers them."""
    from .xlsx_levels import load_levels

    path = current_app.config.get("APPROVED_LEVELS_PATH") or ""
    if not os.path.isfile(path):
        current_app.logger.warning("ai references: %s not found, generating without them", path)
        return []
    key = (path, os.path.getmtime(path))
    if _references["key"] != key:
        parsed = [lv for lv in load_levels(path) if lv["tree"] and not lv["skip"]]
        claimed, out = set(), []
        next_free = max((lv["number"] or 0 for lv in parsed), default=0) + 1
        for lv in parsed:
            number = lv["number"] if lv["number"] not in claimed else None
            if not number:
                number, next_free = next_free, next_free + 1
            claimed.add(number)
            out.append((number, lv["name"], lv["tree"]))
        _references.update(key=key, levels=sorted(out, key=lambda r: r[0]))
    return _references["levels"]


def size_for_level(number):
    """(words, depth) for a level number: the median of the 9 approved levels
    closest to it, so the difficulty curve carries on past the last one."""
    levels = reference_levels()
    if not levels:
        return 40, 4
    nearest = sorted(levels, key=lambda r: abs(r[0] - number))[:9]
    sizes = []
    for _, _, tree in nearest:
        stack, count, depth = [(tree, 1)], 0, 0
        while stack:
            node, d = stack.pop()
            count, depth = count + 1, max(depth, d)
            stack += [(c, d + 1) for c in node.get("children") or []]
        sizes.append((count, depth))
    words = int(median(s[0] for s in sizes))
    depth = int(median(s[1] for s in sizes))
    return max(5, min(MAX_GENERATED_WORDS, words)), max(2, min(MAX_DEPTH, depth))


def _outline_words(node, depth=0, out=None):
    out = [] if out is None else out
    out.append("  " * depth + (node.get("word") or "").strip().upper())
    for child in node.get("children") or []:
        _outline_words(child, depth + 1, out)
    return out


def _derived(key, build):
    """Per-workbook-version memo for indexes built from reference_levels()."""
    if _derived_cache.get("_key") != _references["key"]:
        _derived_cache.clear()
        _derived_cache["_key"] = _references["key"]
    if key not in _derived_cache:
        _derived_cache[key] = build()
    return _derived_cache[key]


_derived_cache = {}


def _level_block(number, name, tree):
    return f"# Level {number}" + (f" ({name})" if name else "") + "\n" + "\n".join(_outline_words(tree))


def _canon(levels):
    """CANON_SIZE levels spread evenly from the first to the last one."""
    n = len(levels)
    if n <= CANON_SIZE:
        return list(levels)
    picks = sorted({round(i * (n - 1) / (CANON_SIZE - 1)) for i in range(CANON_SIZE)})
    return [levels[i] for i in picks]


def _word_levels(levels):
    """word -> numbers of the approved levels using it (root included)."""
    index = {}
    for number, _, tree in levels:
        stack, seen = [tree], set()
        while stack:
            node = stack.pop()
            word = (node.get("word") or "").strip().upper()
            if word and word not in seen:
                seen.add(word)
                index.setdefault(word, []).append(number)
            stack += node.get("children") or []
    return index


def _focus_words(*phrases):
    """Uppercase lookup keys for a request, most specific first: each phrase as a
    whole, then its longer single words (ANCIENT GREECE -> GREECE too)."""
    out = []
    for phrase in phrases:
        w = (phrase or "").strip().upper()
        if w and w != "?" and w not in out:
            out.append(w)
    for phrase in list(out):
        for part in re.split(r"[\s\-]+", phrase):
            if len(part) >= 4 and part not in out:
                out.append(part)
    return out


STYLE_GUIDE_INTRO = (
    "A style guide distilled from all approved levels of the game. It describes "
    "the house style; the levels below show it."
)


def style_guide():
    """The reviewed style guide from STYLE_GUIDE_PATH, re-read when the file changes."""
    path = current_app.config.get("STYLE_GUIDE_PATH") or ""
    if not os.path.isfile(path):
        return ""
    key = (path, os.path.getmtime(path))
    if _style_guide["key"] != key:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        # the file's own header comment is for people, not for the model
        text = re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()
        _style_guide.update(key=key, text=text)
    return _style_guide["text"]


_style_guide = {"key": None, "text": ""}


def _reference_system(levels, *, number=None, focus=()):
    """SYSTEM_PROMPT plus a fixed-size selection of the approved levels.

    The style guide and the canon never change between calls, so they form the
    prompt-cached prefix; the levels near `number` and the ones sharing `focus`
    words follow. The size doesn't grow with the workbook.
    """
    if not levels:
        return SYSTEM_PROMPT
    canon = _derived("canon", lambda: _canon(levels))
    branch_index = _derived("branches", lambda: _branch_index(levels))
    word_levels = _derived("word_levels", lambda: _word_levels(levels))
    by_number = _derived("by_number", lambda: {lv[0]: lv for lv in levels})

    parts = [SYSTEM_PROMPT]
    guide = style_guide()
    if guide:
        parts.append(STYLE_GUIDE_INTRO + "\n\n" + guide)
    parts.append(
        f"The game has {len(levels)} approved levels. Here is a fixed sample of "
        f"{len(canon)} of them, from the first to the last: match their style, size "
        "and difficulty — the further a level is in the game, the bigger and harder "
        "it is. " + COPY_RULE + "\n\n" + "\n\n".join(_level_block(*lv) for lv in canon)
    )

    shown = {lv[0] for lv in canon}
    used = sum(len(p) for p in parts)

    def add(title, blocks):
        nonlocal used
        kept = []
        for block in blocks:
            if used + len(block) > REFERENCE_CHAR_BUDGET:
                current_app.logger.warning("ai references cut (char budget) in: %s", title)
                break
            kept.append(block)
            used += len(block)
        if kept:
            parts.append(title + "\n\n" + "\n\n".join(kept))

    if number:
        near = [lv for lv in sorted(levels, key=lambda r: (abs(r[0] - number), r[0]))
                if lv[0] not in shown][:NEAREST_SIZE]
        shown |= {lv[0] for lv in near}
        add(f"The approved levels closest to this one (level {number}), for its size "
            "and difficulty:", [_level_block(*lv) for lv in sorted(near)])

    words = _focus_words(*focus)
    if words:
        # levels using the most specific words first, nearer numbers breaking ties
        score = {}
        for rank, word in enumerate(words):
            for n in word_levels.get(word, ()):
                score[n] = min(score.get(n, rank), rank)
        related = sorted((n for n in score if n not in shown),
                         key=lambda n: (score[n], abs(n - (number or n)), n))[:RELATED_SIZE]
        add("Approved levels that use words from this request — their branches are "
            "taken, don't reproduce them:", [_level_block(*by_number[n]) for n in sorted(related)])

        lines = []
        for word in words:
            for n, kids in branch_index.get(word, ()):
                lines.append(f"{word} > {', '.join(sorted(kids))} (level {n})")
        if lines:
            add("Approved branches of words in this request. These exact sets of "
                "children are taken; if you use one of these words with children, "
                "give it different ones:", ["\n".join(lines[:RELATED_BRANCHES])])
    return "\n\n".join(parts)


def _branch_index(levels):
    """word -> [(level number, its children's words)] for every approved branch."""
    index = {}
    for number, _, tree in levels:
        stack = [tree]
        while stack:
            node = stack.pop()
            kids = node.get("children") or []
            words = frozenset((k.get("word") or "").strip().upper() for k in kids) - {""}
            if len(words) >= 2:
                index.setdefault((node.get("word") or "").strip().upper(), []).append((number, words))
            stack += kids
    return index


def _copied_branches(node, index):
    """Branches whose children mostly repeat an approved branch of the same word.

    Two shared children are the floor (LOCK > KEY is a pair, not a copy), and
    three quarters of the smaller set have to match.
    """
    found = []
    word = (node.get("word") or "").strip().upper()
    kids = frozenset((k.get("word") or "").strip().upper() for k in node.get("children") or []) - {""}
    for number, ref in index.get(word, ()) if len(kids) >= 2 else ():
        shared = kids & ref
        if len(shared) >= 2 and len(shared) >= 0.75 * min(len(kids), len(ref)):
            found.append(f"{word} > {', '.join(sorted(shared))} (level {number})")
            break
    for child in node.get("children") or []:
        found += _copied_branches(child, index)
    return found


def _tree_stats(tree):
    """Shape numbers of one level, for the style guide."""
    words = phrases = leaves = single = 0
    depth, fanouts = 0, []
    stack = [(tree, 1)]
    while stack:
        node, d = stack.pop()
        kids = node.get("children") or []
        word = (node.get("word") or "").strip()
        words += 1
        phrases += bool(re.search(r"[\s\-]", word))
        depth = max(depth, d)
        if kids:
            fanouts.append(len(kids))
            single += len(kids) == 1
        else:
            leaves += 1
        stack += [(k, d + 1) for k in kids]
    return {
        "words": words, "depth": depth, "root": len(tree.get("children") or []),
        "phrases": phrases / words, "leaves": leaves / words,
        "max_fanout": max(fanouts, default=0), "single": single / max(1, len(fanouts)),
    }


def style_stats(levels, bands=4):
    """Exact shape numbers per stretch of the game, as a markdown table."""
    rows = []
    size = max(1, -(-len(levels) // bands))
    for i in range(0, len(levels), size):
        chunk = levels[i:i + size]
        st = [_tree_stats(t) for _, _, t in chunk]
        med = lambda k: median(x[k] for x in st)
        rows.append(
            f"| {chunk[0][0]}–{chunk[-1][0]} | {len(chunk)} | {med('words'):.0f} "
            f"({min(x['words'] for x in st)}–{max(x['words'] for x in st)}) | {med('depth'):.0f} "
            f"| {med('root'):.0f} | {med('max_fanout'):.0f} | {med('single'):.0%} "
            f"| {med('leaves'):.0%} | {med('phrases'):.0%} |"
        )
    return (
        "Medians per level. Shares are of that level's words (leaves, phrases) or of its "
        "parents (one child).\n\n"
        "| Levels | Count | Words (range) | Depth | Root branches | Widest node "
        "| Parents with one child | Leaves | Phrase words |\n"
        "|---|---|---|---|---|---|---|---|---|\n" + "\n".join(rows)
    )


GUIDE_PROMPT = (
    "Below are approved levels of the game (a sample spread over the whole game when "
    "there are many) and exact shape numbers for each stretch of it. Write the house "
    "style guide that another model will read before designing new levels. It replaces "
    "showing that model every level, so it must capture what makes these levels what "
    "they are. Write in English, as direct instructions, in markdown with these "
    "sections: Shape of a level; How a child belongs to its parent (each kind of link "
    "with two or three real examples taken from the levels, written PARENT > CHILD); "
    "Choosing words (single words vs phrases, proper nouns, concrete vs abstract, "
    "difficulty of vocabulary); How levels change across the game (early vs late, use "
    "the numbers); What approved levels never do. Only state what the levels actually "
    "show — no generic advice. Keep it under 900 words. Don't repeat the numbers table, "
    "it is appended to the guide as it is. Don't list whole levels. Never contradict "
    "the uniqueness rule: inside one level every word appears once and fits exactly "
    "one parent; only across different levels may words repeat."
)


def build_style_guide(model=None):
    """(markdown guide, number of levels used) from the approved levels."""
    levels = reference_levels()
    if not levels:
        raise AIFailed("No approved levels found — nothing to learn the style from.")
    sample, used = [], 0
    # every level while they fit, an even spread once they don't
    step = max(1, -(-sum(len(_level_block(*lv)) for lv in levels) // 300_000))
    for lv in levels[::step]:
        block = _level_block(*lv)
        used += len(block)
        sample.append(block)
    stats = style_stats(levels)
    schema = {
        "type": "object",
        "properties": {"guide": {"type": "string"}},
        "required": ["guide"],
        "additionalProperties": False,
    }
    prompt = GUIDE_PROMPT + "\n\nShape numbers:\n" + stats + "\n\nLevels:\n\n" + "\n\n".join(sample)
    guide = _complete(prompt, schema, "style_guide", model=model).get("guide", "").strip()
    if not guide:
        raise AIFailed("The model returned an empty style guide.")
    return guide + "\n\n## Shape numbers (computed from the levels, exact)\n\n" + stats + "\n", len(sample)


class AIUnavailable(RuntimeError):
    """No API key configured."""


class AIFailed(RuntimeError):
    """The model call itself failed — timeout, rate limit, refusal…"""


def is_configured():
    return bool(current_app.config.get("OPENAI_API_KEY"))


def _client():
    if not is_configured():
        raise AIUnavailable("OPENAI_API_KEY is not configured on the server.")
    from openai import OpenAI

    # the SDK defaults to a 10 minute timeout and 2 retries, which shows up in
    # the UI as a button stuck on "Applying…" forever
    # no retries either: retrying a timeout just doubles the time the user
    # stares at a spinner before finding out it failed
    return OpenAI(
        api_key=current_app.config["OPENAI_API_KEY"],
        timeout=current_app.config.get("OPENAI_TIMEOUT", 45),
        max_retries=0,
    )


def _complete(user_prompt, schema, schema_name, *, model=None, system=SYSTEM_PROMPT):
    import openai

    client = _client()
    model_id = _pick_model(model)
    kwargs = {}
    # GPT-5 models reason before answering, and on the flagship the default
    # effort turns a two-second edit into a multi-minute one. These are small
    # structured tasks, so keep the thinking short.
    if model_id.startswith("gpt-5"):
        kwargs["reasoning_effort"] = current_app.config.get("OPENAI_REASONING_EFFORT", "low")

    started = time.perf_counter()
    try:
        resp = client.chat.completions.create(
            model=model_id,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user_prompt},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": schema_name, "schema": schema, "strict": True},
            },
            **kwargs,
        )
    except openai.APITimeoutError:
        took = time.perf_counter() - started
        current_app.logger.warning("ai %s model=%s TIMEOUT after %.1fs", schema_name, model_id, took)
        raise AIFailed(f"{model_id} did not answer within {took:.0f}s. Try a faster model.")
    except openai.APIError as err:
        took = time.perf_counter() - started
        current_app.logger.warning("ai %s model=%s FAILED %.1fs %s", schema_name, model_id, took, err)
        if {getattr(err, "code", ""), getattr(err, "type", "")} & {
            "insufficient_quota", "credit_balance_exhausted"
        }:
            raise AIFailed("The OpenAI account is out of credits — top it up to use AI.")
        raise AIFailed(f"{model_id}: {getattr(err, 'message', None) or err}")

    usage = getattr(resp, "usage", None)
    details = getattr(usage, "prompt_tokens_details", None)
    current_app.logger.info(
        "ai %s model=%s effort=%s %.1fs tokens=%s/%s cached=%s",
        schema_name, model_id, kwargs.get("reasoning_effort", "-"),
        time.perf_counter() - started,
        getattr(usage, "completion_tokens", "?"), getattr(usage, "total_tokens", "?"),
        getattr(details, "cached_tokens", "?"),
    )
    return json.loads(resp.choices[0].message.content)


def _decorate(node, depth=0, hide_from_depth=1):
    """Turn a bare {word, children} tree into the designer's node format."""
    return {
        "word": _clean_word(node.get("word")),
        "hidden": depth >= hide_from_depth,
        "children": [
            _decorate(c, depth + 1, hide_from_depth) for c in node.get("children") or []
        ],
    }


def _cap_words(node, limit):
    """Keep the first `limit` words in breadth-first order, so a runaway answer
    loses leaves on the deepest level rather than whole branches."""
    kept, queue = 1, [node]
    while queue:
        current = queue.pop(0)
        kids = []
        for child in current.get("children") or []:
            if kept >= limit:
                break
            kids.append(child)
            kept += 1
        current["children"] = kids
        queue += kids
    return node


def generate_tree(topic, *, words=40, depth=4, hide_from_depth=1, number=None, model=None):
    """Generate a level tree for a topic, shaped like the approved levels."""
    words = max(5, min(MAX_GENERATED_WORDS, words))
    branches = "2 or 3" if words < 20 else "4 to 7"
    prompt = (
        f"Build a word tree for the topic '{topic}'. The root word is the topic itself. "
        f"Aim for about {words} words in total, counting the root, and never more than "
        f"{MAX_GENERATED_WORDS}. The tree is at most {depth} levels deep (the root is level 1). "
        f"Give the root {branches} branches that each look at the theme from a different "
        "angle. Keep the branches uneven, the way the approved levels are: one word gets "
        "five children, another one or none, and only some branches reach the deepest "
        "level. A word without children has an empty children list. "
        "Each child must belong to its own parent and must not fit its parent's siblings "
        "or any word higher up the tree. " + UNIQUE_RULE + " " + COPY_RULE
    )
    levels = reference_levels()
    system = _reference_system(levels, number=number, focus=[topic])
    index = _derived("branches", lambda: _branch_index(levels))

    def attempt(extra_banned=(), copied=()):
        text = prompt
        if extra_banned:
            text += (
                " Your previous answer reused these words; do not use any of them: "
                + ", ".join(sorted(extra_banned)) + "."
            )
        if copied:
            text += " Your previous answer copied these approved branches; change them: " + "; ".join(copied) + "."
        answer = _complete(text, _tree_schema(depth), "word_tree", model=model, system=system)
        raw = _decorate(_cap_words(answer, MAX_GENERATED_WORDS), hide_from_depth=hide_from_depth)
        return raw, _blank_duplicates(raw, set()), _copied_branches(raw, index)

    tree, rejected, copied = attempt()
    if rejected or copied:
        retry = attempt(set(rejected), copied)
        # fewer problems only wins if the retry is still a full level: once it
        # came back as 4 words instead of 73, which has no problems either
        if (len(retry[1]) + len(retry[2]) < len(rejected) + len(copied)
                and _count_words(retry[0]) >= 0.6 * _count_words(tree)):
            tree, rejected, copied = retry
    return tree, copied


def _count_words(node):
    return 1 + sum(_count_words(c) for c in node.get("children") or [])


def _shape_depth(shape):
    kids = shape.get("children") or []
    return 1 + max((_shape_depth(k) for k in kids), default=0)


def _outline(shape, label="?", depth=0, out=None):
    """The requested shape as an indented list of slots the model must fill."""
    out = [] if out is None else out
    out.append("  " * depth + "- " + label)
    for k in shape.get("children") or []:
        _outline(k, "?", depth + 1, out)
    return "\n".join(out) if depth == 0 else out


def _fit_shape(raw, shape):
    """Force the model's answer onto the requested shape."""
    node = {"word": _clean_word(raw.get("word"))}
    kids = shape.get("children") or []
    if kids:
        raw_kids = raw.get("children") or []
        node["children"] = [
            _fit_shape(raw_kids[i] if i < len(raw_kids) else {}, k)
            for i, k in enumerate(kids)
        ]
    return node


def regenerate_branch(word, shape, *, path=None, avoid=None, keep_word=False, topic="",
                      number=None, model=None):
    """Re-generate a node and its whole subtree, keeping the existing shape.

    `word` may be empty — an unnamed node the editor wants filled in. `shape` is
    the subtree stripped down to nesting only: {"children": [...]}. The result
    has exactly the same nesting, so the caller can map the new words onto the
    existing nodes in place and keep ids/flags/offsets.
    """
    word = (word or "").strip()
    keep_word = keep_word and bool(word)
    depth = min(MAX_DEPTH, _shape_depth(shape))
    banned = {w.upper() for w in (avoid or []) if w}
    if keep_word:
        banned.discard(word.upper())

    parents = [p for p in (path or [])[:-1] if p and p != "?"]
    subtree = " and its subtree" if shape.get("children") else ""

    lines = []
    if keep_word:
        lines.append(f"Keep the root word '{word}' exactly as it is and rebuild everything below it.")
    elif word:
        lines.append(
            f"Replace the word '{word}' with a different, better-fitting word, "
            "then rebuild its entire subtree around the new word."
        )
    elif parents:
        lines.append(
            f"This slot has no word yet. Choose the word that belongs here as a "
            f"child of '{parents[-1]}'{subtree}."
        )
    elif topic:
        lines.append(f"This slot has no word yet. Build it{subtree} for a level about '{topic}'.")
    else:
        lines.append(f"This slot has no word yet. Choose a broad category word for it{subtree}.")
    if path:
        lines.append("Its position in the tree, from the root down: " + " > ".join(path) + ".")
    lines.append(
        "The answer must match this outline exactly — one word per slot, "
        "no slot left empty, no extra nodes:\n" + _outline(shape, word if keep_word else "?") + "\n"
    )
    lines.append("Every child must belong to its own parent, in the ways the approved levels show.")
    lines.append(UNIQUE_RULE)
    lines.append(COPY_RULE)
    levels = reference_levels()
    # the word itself and its parents first, then the rest of the level
    focus = [word, *reversed(parents), topic, *(avoid or [])]
    system = _reference_system(levels, number=number, focus=focus)
    index = _derived("branches", lambda: _branch_index(levels))

    def attempt(extra_banned=(), copied=()):
        prompt = list(lines)
        blocked = sorted(banned | set(extra_banned))
        if blocked:
            prompt.append(
                "These words are already used elsewhere in the level — none of them "
                "may appear in your answer: " + ", ".join(blocked) + "."
            )
        if copied:
            prompt.append("Your previous answer copied these approved branches; change them: "
                          + "; ".join(copied) + ".")
        node = _fit_shape(_complete(" ".join(prompt), _tree_schema(depth), "word_branch",
                                    model=model, system=system), shape)
        taken = set(banned)
        if not keep_word:
            return node, _blank_duplicates(node, taken), _copied_branches(node, index)
        node["word"] = word.upper()                  # the root word is off limits
        taken.add(node["word"])
        rejected = []
        for child in node.get("children") or []:
            rejected += _blank_duplicates(child, taken)
        return node, rejected, _copied_branches(node, index)

    # one retry with the clashes spelled out, then leave slots empty
    out, rejected, copied = attempt()
    if rejected or copied:
        retry = attempt(rejected, copied)
        if len(retry[1]) + len(retry[2]) < len(rejected) + len(copied):
            out, rejected, copied = retry
    return out, copied


EDIT_SYSTEM = (
    SYSTEM_PROMPT + " You edit an existing level tree on command. You never chat, "
    "explain or ask questions — you only return the updated tree. Apply exactly "
    "what the instruction asks for and leave everything else untouched: keep every "
    "other word spelled as it is, keep the existing hidden flags, and keep the "
    "existing order of children. Any word you add is hidden (true) unless the "
    "instruction says otherwise, so the player has to place it. " + UNIQUE_RULE
)


def _edit_schema(depth):
    """Tree schema including the hidden flag, so an edit can move words in and out
    of the word bank as well as rename or restructure them."""
    schema = {
        "type": "object",
        "properties": {"word": {"type": "string"}, "hidden": {"type": "boolean"}},
        "required": ["word", "hidden"],
        "additionalProperties": False,
    }
    if depth > 1:
        schema["properties"]["children"] = {"type": "array", "items": _edit_schema(depth - 1)}
        schema["required"].append("children")
    return schema


def _strip_for_prompt(node, depth=0):
    """The tree as the model should see it: words, flags, nesting. No ids or offsets."""
    out = {"word": (node.get("word") or "").strip().upper(), "hidden": bool(node.get("hidden"))}
    kids = [_strip_for_prompt(c, depth + 1) for c in node.get("children") or []]
    if kids:
        out["children"] = kids
    return out


def _clean_edited(node, depth=0):
    out = {
        "word": _clean_word(node.get("word")),
        "hidden": bool(node.get("hidden")),
        "children": [_clean_edited(c, depth + 1) for c in node.get("children") or []],
    }
    return out


def _find_duplicates(node, seen=None, dupes=None):
    seen = set() if seen is None else seen
    dupes = [] if dupes is None else dupes
    word = (node.get("word") or "").strip().upper()
    if word:
        if word in seen and word not in dupes:
            dupes.append(word)
        seen.add(word)
    for child in node.get("children") or []:
        _find_duplicates(child, seen, dupes)
    return dupes


def edit_tree(instruction, tree, *, model=None, topic=""):
    """Apply a plain-language instruction to a whole tree and return the new one.

    Nothing is auto-blanked here: this is the user's own tree, so a clash is
    reported back instead of quietly emptying a word they may have typed.
    """
    current = _strip_for_prompt(tree or {})
    prompt = [
        "Here is the current tree as JSON:", json.dumps(current, ensure_ascii=False),
    ]
    if topic:
        prompt.append(f"The level is called '{topic}'.")
    prompt += [
        "Apply this instruction to it:", instruction.strip(),
        "Return the complete updated tree — every node, not just the part you changed.",
        f"The tree must be at most {MAX_DEPTH} levels deep.",
    ]
    raw = _complete(
        "\n".join(prompt), _edit_schema(MAX_DEPTH), "tree_edit",
        model=model, system=EDIT_SYSTEM,
    )
    out = _clean_edited(raw)
    return out, _find_duplicates(out)


def suggest_children(word, *, path=None, count=4, avoid=None, model=None):
    """Suggest child words for a single node."""
    schema = {
        "type": "object",
        "properties": {"words": {"type": "array", "items": {"type": "string"}}},
        "required": ["words"],
        "additionalProperties": False,
    }
    banned = {w.upper() for w in (avoid or []) if w}
    lines = [f"Suggest {count} child words for the word '{word}'."]
    if path:
        lines.append("Its position in the tree, from the root down: " + " > ".join(path) + ".")
    lines.append(UNIQUE_RULE)

    def attempt(n, blocked):
        prompt = [f"Suggest {n} child words for the word '{word}'."] + lines[1:]
        if blocked:
            prompt.append(
                "None of these already-used words may be suggested: "
                + ", ".join(sorted(blocked)) + "."
            )
        result = _complete(" ".join(prompt), schema, "child_words", model=model)
        out = []
        for raw in result.get("words", []):
            w = _clean_word(raw)
            if w and w not in blocked and w not in out:
                out.append(w)
        return out

    words = attempt(count, banned)
    if len(words) < count:   # duplicates were dropped — ask once more for the rest
        words += attempt(count - len(words), banned | set(words))[: count - len(words)]
    return words[:count]


def suggest_topics(count, *, avoid=()):
    """New level themes that none of the approved levels or `avoid` cover yet."""
    schema = {
        "type": "object",
        "properties": {"topics": {"type": "array", "items": {"type": "string"}}},
        "required": ["topics"],
        "additionalProperties": False,
    }
    taken = {a.strip().upper() for a in avoid if a}
    for _, name, tree in reference_levels():
        taken |= {re.sub(r"\s*\(.*\)$", "", name).upper(), tree["word"]}

    def attempt(n, blocked):
        prompt = (
            f"Suggest {n} themes for new Word Tree levels. A theme is one to three words, "
            "broad enough for 30-60 associated words in several distinct branches, and "
            "something every adult player recognises (like the existing ones: FOOD, LUCK, "
            "HOTEL, FAIRY TALES, ANCIENT GREECE, SECRETS). Mix concrete places and things "
            "with abstract ideas. Do not suggest any theme that already exists or is "
            "a near-synonym or a plural/singular of one: " + ", ".join(sorted(blocked)) + "."
        )
        out = []
        for raw in _complete(prompt, schema, "level_topics").get("topics", []):
            topic = _clean_word(raw)
            if topic and topic not in blocked and topic not in out:
                out.append(topic)
        return out

    topics = attempt(count, taken)
    if len(topics) < count:
        topics += attempt(count - len(topics), taken | set(topics))[: count - len(topics)]
    return topics[:count]
