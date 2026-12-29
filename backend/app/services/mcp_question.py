"""What the user reads in a question about an assistant's call (mcp_access.Approvals.ask).

The assistant writes every argument, so it could decide what the user doesn't see. The rule: what is allowed is
shown whole, or marked as not whole, and can't be hidden by its form (blanks, control characters, order, a
line that looks like another argument). Only the display goes through here; a call or script runs as sent.
Pure: no other part of the backend is imported.
"""

import json
import re
import unicodedata
from dataclasses import dataclass, field

MAX_CHARS = 20_000  # a call's arguments, as shown; a longer call is refused before anyone is asked
CONTENT_CHARS = 20_000  # of a file's new content; the rest is counted
PLAN_CONTENT_CHARS = 200_000  # of all the contents in one script's plan
DETAIL_CHARS = 500  # the short form, for a place with little room (the Claude Code add-on)
LONG_VALUE = 120  # a value longer than this comes after the short ones
CONTENT = "content"

# Letters, marks and symbols that are drawn as nothing: Unicode's "default ignorable" ones that aren't Cf or Cn, and blanks
# with a name of their own (a braille blank, a null notehead, hieroglyphs' blanks, joiners).
_BLANK = {
    chr(c)
    for first, last in ((0x34F, 0x34F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2800, 0x2800), (0x2D7F, 0x2D7F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0),
                        (0x1107F, 0x1107F), (0x13441, 0x13446), (0x16FE4, 0x16FE4), (0x1D159, 0x1D159), (0xE0100, 0xE01EF))
    for c in range(first, last + 1)
}
MARKS_MAX = 4  # on one letter; more are drawn over the lines beside it. Hindi, Thai, Hebrew and Vietnamese need fewer
_BLANKS = re.compile(r"[ \t]{40,}")
_BLANK_LINES = re.compile(r"\n(?:[ \t]*\n){5,}")


class TooLong(ValueError):
    """The user couldn't be shown the whole call."""


def _unseen(ch: str) -> bool:
    if ch in "\n\t ":
        return False
    # Cc, Cf: control, zero-width, bidirectional; Zs, Zl, Zp: other blanks and line ends; Co, Cn, Cs: no picture.
    return ch in _BLANK or unicodedata.category(ch) in ("Cc", "Cf", "Zs", "Zl", "Zp", "Co", "Cn", "Cs")


def _written_out(text: str) -> str:
    out, marks = [], 0
    for i, ch in enumerate(text):
        category = unicodedata.category(ch)
        marks = marks + 1 if category in ("Mn", "Me") else 0
        # The sign that makes a symbol an emoji (❤️, 1️⃣) belongs to it; anywhere else it is unseen.
        emoji = ch == "\ufe0f" and i > 0 and (unicodedata.category(text[i - 1]) == "So" or text[i + 1 : i + 2] == "\u20e3") and not _unseen(text[i - 1])
        out.append(_escaped(ch) if marks > MARKS_MAX or (_unseen(ch) and not emoji) else ch)
    return "".join(out)


def _escaped(ch: str) -> str:
    return f"\\u{ord(ch):04x}" if ord(ch) < 0x10000 else f"\\U{ord(ch):08x}"


def visible(text: str) -> tuple[str, bool]:
    """The text with everything that can't be seen written out (`\\u202e`, `[600 spaces]`), and whether
    there was any. Ordinary text and code come back as they are (CRLF as a line end)."""
    text = text.replace("\r\n", "\n")
    out = text
    if not (text.isascii() and text.replace("\n", "").replace("\t", "").isprintable()):
        out = _written_out(text)
    out = _BLANKS.sub(lambda m: f"[{len(m.group())} spaces]", out)
    out = _BLANK_LINES.sub(lambda m: f"\n[{m.group().count(chr(10)) - 1} blank lines]\n", out)
    return out, out != text


def one_line(text: str) -> tuple[str, bool]:
    """`visible`, on one line: names, targets, list entries."""
    out, hidden = visible(text)
    return out.replace("\n", "\\n").replace("\t", "\\t"), hidden or "\n" in out or "\t" in out


def _value(v) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, (list, tuple)):  # one per line; an entry's own line breaks don't look like more entries
        return "\n".join(x.replace("\n", "\\n") if isinstance(x, str) else _value(x) for x in v)
    if isinstance(v, dict):
        return "\n".join(f"{k}: {x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)}".replace("\n", "\\n") for k, x in v.items())
    return json.dumps(v, ensure_ascii=False)


def content(args: dict, limit: int = CONTENT_CHARS) -> dict | None:
    """The new content of a file: {value, chars, omitted}, `omitted` characters of it not shown."""
    if CONTENT not in args:
        return None
    text = _value(args[CONTENT])
    shown = text[: max(0, min(limit, CONTENT_CHARS))]
    value, hidden = visible(shown)
    return {"value": value, "chars": len(text), "omitted": len(text) - len(shown), **({"hidden": True} if hidden else {})}


@dataclass
class Asked:
    """A call's arguments for its question."""

    fields: list[dict] = field(default_factory=list)  # {name, value} in the order shown; the content last, with chars / omitted
    hidden: bool = False  # something that can't be seen was written out

    def text(self) -> str:
        """All of it as plain text; a value's further lines are indented, so they don't look like arguments."""
        return "\n".join(f"{f['name']}: " + f["value"].replace("\n", "\n  ") + (f"\n  … {f['omitted']} more characters not shown" if f.get("omitted") else "") for f in self.fields)

    def short(self) -> tuple[str, bool]:
        """`text` for a place with little room, and whether it is cut (it then says so)."""
        text = self.text()
        if len(text) <= DETAIL_CHARS:
            return text, any(f.get("omitted") for f in self.fields)
        kept = text[: DETAIL_CHARS - 60]
        return f"{kept}\n… {len(text) - len(kept)} more characters: read it in Pierside", True


def asked(args: dict, target: str = "") -> Asked:
    """TooLong when the user couldn't be shown all of it (a file's content is counted apart)."""
    out = Asked()
    out.hidden = isinstance(ref := args.get("container"), str) and one_line(ref)[1]  # drawn as the target
    for k, v in args.items():
        if k in ("container", CONTENT) or v is None or v == "":
            continue
        value, hidden = visible(_value(v))
        out.fields.append({"name": k, "value": value})
        out.hidden |= hidden
    size = len(target) + sum(len(f["name"]) + len(f["value"]) for f in out.fields)
    if size > MAX_CHARS:
        raise TooLong(f"This call is too long to show the user ({size} characters; at most {MAX_CHARS}), so they weren't asked and nothing was done. Pass smaller arguments.")
    out.fields.sort(key=lambda f: len(f["value"]) > LONG_VALUE)  # a long one doesn't bury `user: root`
    if (c := content(args)) is not None:
        out.fields.append({"name": CONTENT, **c})
        out.hidden |= "hidden" in c
    return out


# What a plan's line itself uses, and what can't be told apart without quotes.
_NEEDS_QUOTES = re.compile(r'[;"()\[\]⏎\n\t]|: |:$|^ | $|^$|^\{\}$')
_WRITTEN_OUT = re.compile(r"\[(?=\d+ (?:spaces|blank lines)\])")  # typed like what `visible` writes for blanks
_ENGINE = re.compile(r"(\[[^\[\]]*\] )?(.*)", re.S)  # mcp_invoke puts the engine before the target


def _quoted(text: str) -> str:
    """One value on a plan's line. As it is when nothing in it can be taken for the line's own `;`, `name: `,
    brackets or line-break sign; else in quotes, with a typed quote, backslash or such sign marked by a backslash."""
    shown, hidden = visible(text)
    if not hidden and not _NEEDS_QUOTES.search(shown):
        return shown
    text = text.replace("\\", "\\\\").replace('"', '\\"').replace("⏎", "\\⏎").replace("\t", "\\t")
    return '"' + visible(_WRITTEN_OUT.sub(r"\\[", text))[0].replace("\n", " ⏎ ") + '"'


def _on_a_line(v) -> str:
    one = lambda x: _quoted(x if isinstance(x, str) else json.dumps(x, ensure_ascii=False))  # noqa: E731
    if isinstance(v, dict) and v:
        return " ⏎ ".join(f"{_quoted(str(k))}: {one(x)}" for k, x in v.items())
    if isinstance(v, (list, tuple)) and v:
        return " ⏎ ".join(one(x) for x in v)
    return _quoted(v) if isinstance(v, str) else json.dumps(v, ensure_ascii=False)


def plan_line(name: str, args: dict, target: str) -> str:
    """A planned change on one line, a file's content by its length (shown apart). Two different calls never
    give the same line: one argument's text can't pass for further arguments."""
    parts = [f"{f['name']}: " + (f"{f['chars']} characters" if f["name"] == CONTENT else _on_a_line(args[f["name"]])) for f in asked(args, target).fields]
    engine, on = _ENGINE.fullmatch(target).groups()
    return " ".join(x for x in (name.replace("_", " "), (one_line(engine)[0] if engine else "") + (_quoted(on) if on else ""), f"({'; '.join(parts)})" if parts else "") if x)
