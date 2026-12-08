"""Render delimited LaTeX as readable text for chat transports."""

import re
from collections.abc import Iterator

_GREEK_NAMES = (
    "alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa",
    "lambda", "mu", "nu", "xi", "omicron", "pi", "rho", "sigma", "tau", "upsilon", "phi",
    "chi", "psi", "omega",
)
_SYMBOLS = {
    **dict(zip(_GREEK_NAMES, "αβγδεζηθικλμνξοπρστυφχψω", strict=True)),
    **dict(zip((name.capitalize() for name in _GREEK_NAMES), "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩ",
               strict=True)),
    "varepsilon": "ε", "epsilon": "ϵ", "varphi": "φ", "phi": "ϕ",
    "vartheta": "ϑ", "varrho": "ϱ", "varsigma": "ς", "varpi": "ϖ", "varkappa": "ϰ",
    "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥", "ne": "≠", "neq": "≠",
    "approx": "≈", "equiv": "≡", "sim": "∼", "propto": "∝",
    "pm": "±", "mp": "∓", "times": "×", "cdot": "·", "div": "÷",
    "infty": "∞", "partial": "∂", "nabla": "∇",
    "forall": "∀", "exists": "∃", "neg": "¬", "lnot": "¬",
    "land": "∧", "wedge": "∧", "lor": "∨", "vee": "∨",
    "in": "∈", "notin": "∉", "subset": "⊂", "subseteq": "⊆", "supset": "⊃",
    "supseteq": "⊇", "cup": "∪", "cap": "∩", "emptyset": "∅", "varnothing": "∅",
    "to": "→", "rightarrow": "→", "leftarrow": "←", "leftrightarrow": "↔",
    "Rightarrow": "⇒", "implies": "⇒", "Leftarrow": "⇐", "Leftrightarrow": "⇔",
    "iff": "⇔", "mapsto": "↦",
    "dots": "…", "ldots": "…", "cdots": "…",
    "sum": "∑", "prod": "∏", "int": "∫", "iint": "∬", "iiint": "∭", "oint": "∮",
    "prime": "′", "angle": "∠", "perp": "⊥", "parallel": "∥",
    "langle": "⟨", "rangle": "⟩", "lvert": "|", "rvert": "|",
    "lVert": "‖", "rVert": "‖", "|": "‖", "mid": "∣",
    ",": " ", ";": " ", ":": " ", " ": " ", "quad": " ", "qquad": " ", "!": "",
    "limits": "", "nolimits": "", "displaystyle": "", "textstyle": "",
}
_WRAPPERS = {"text", "mathrm", "mathbf", "mathit", "mathcal", "operatorname", "boxed"}
_SIZING = {
    "left", "right", "middle", "big", "Big", "bigg", "Bigg",
    "bigl", "bigr", "Bigl", "Bigr", "biggl", "biggr", "Biggl", "Biggr",
}
_ACCENTS = {
    "bar": "\u0304", "overline": "\u0304", "hat": "\u0302",
    "vec": "\u20d7", "tilde": "\u0303", "dot": "\u0307",
}
_BLACKBOARD = dict(zip("RNZQCEP", "ℝℕℤℚℂ𝔼ℙ", strict=True))
_SUPERSCRIPTS = str.maketrans("0123456789+-=()in", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁱⁿ")
_SUBSCRIPTS = str.maketrans(
    "0123456789+-=()aehijklmnoprstuvx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ"
)
_SUFFIXES = "".join(map(chr, (*_SUPERSCRIPTS.values(), *_SUBSCRIPTS.values())))
_ATOMIC = re.compile(rf"(?:[^\W\d_]|∞|\d+(?:\.\d+)?)[{_SUFFIXES}]*")
_COMMAND = re.compile(r"\\([A-Za-z]+|[^\r\n])")
_SPACES = re.compile(r"[ \t]+")


def _clean(value: str) -> str:
    return "\n".join(_SPACES.sub(" ", line).strip() for line in value.split("\n")).strip()


def _script(value: str, alphabet: dict[int, int]) -> str | None:
    if value and all(ord(char) in alphabet for char in value):
        return value.translate(alphabet)
    return None


def _group_if_compound(value: str) -> str:
    return value if _ATOMIC.fullmatch(value) else f"({value})"


class _MathParser:
    def __init__(self, source: str) -> None:
        self.source = source
        self.pos = 0

    def _take(self, token: str) -> bool:
        if self.source.startswith(token, self.pos):
            self.pos += len(token)
            return True
        return False

    def _skip_space(self) -> None:
        while self.pos < len(self.source) and self.source[self.pos].isspace():
            self.pos += 1

    def _group(self, *, preserve_space: bool = False) -> str:
        self._skip_space()
        if not self._take("{"):
            raise ValueError("expected a braced argument")
        content = self.expression("}")
        return content if preserve_space else _clean(content)

    def _environment(self, name: str) -> str:
        # Parse nested groups and environments before treating separators as row or column breaks.
        body = _clean(self.expression(r"\end", environment=name))
        if self._group() != name:
            raise ValueError("mismatched math environment")
        if name in {"pmatrix", "bmatrix", "vmatrix"}:
            return "[" + "; ".join(body.splitlines()) + "]"
        return body

    def _command(self) -> str:
        match = _COMMAND.match(self.source, self.pos)
        if match is None:
            raise ValueError("incomplete math command")
        self.pos = match.end()
        name = match[1]
        if name in {"frac", "dfrac", "tfrac"}:
            numerator = _group_if_compound(self._group())
            denominator = _group_if_compound(self._group())
            return f"{numerator}/{denominator}"
        if name == "sqrt":
            self._skip_space()
            if self._take("["):
                index = _clean(self.expression("]"))
                prefix = _script(index, _SUPERSCRIPTS) or index
                return f"{prefix}√({self._group()})"
            return "√" + _group_if_compound(self._group())
        if name == "begin":
            return self._environment(self._group())
        if name in _WRAPPERS:
            return self._group(preserve_space=name == "text")
        if name == "mathbb":
            return self._group().translate(str.maketrans(_BLACKBOARD))
        if name in _ACCENTS:
            return "".join(char + _ACCENTS[name] if char.isalpha() else char
                           for char in self._group())
        if name in _SIZING:
            self._skip_space()
            self._take(".")  # An invisible delimiter, as in \left. ... \right|.
            return ""
        # Named functions (including max, lim, sin, and log) are already readable as words.
        return _SYMBOLS.get(name, name)

    def _script_argument(self) -> str:
        self._skip_space()
        if self.pos == len(self.source) or self.source[self.pos] in "}^_":
            raise ValueError("missing script argument")
        if self.source[self.pos] == "{":
            return self._group()
        if self.source[self.pos] == "\\":
            return self._command()
        char = self.source[self.pos]
        self.pos += 1
        return char

    def expression(self, stop: str = "", *, environment: str = "") -> str:
        pieces: list[str] = []
        while self.pos < len(self.source):
            if stop and self._take(stop):
                return "".join(pieces)
            char = self.source[self.pos]
            if char == "\\":
                if environment and self._take(r"\\"):
                    pieces.append("\n")
                else:
                    pieces.append(self._command())
                continue
            if char == "{":
                pieces.append(self._group())
                continue
            if char == "}":
                raise ValueError("unexpected closing brace")
            self.pos += 1
            if char in "^_":
                while pieces and pieces[-1].isspace():
                    pieces.pop()
                argument = self._script_argument()
                if char == "^":
                    pieces.append(_script(argument, _SUPERSCRIPTS) or f"^({argument})")
                elif pieces and pieces[-1] in {"∫", "∬", "∭", "∮"} and (
                    argument.startswith("[") and argument.endswith("]")
                ):
                    pieces.append(argument)
                else:
                    pieces.append(_script(argument, _SUBSCRIPTS) or f"({argument})")
            elif char == "&" and environment:
                while pieces and pieces[-1].isspace() and pieces[-1] != "\n":
                    pieces.pop()
                if environment == "cases":
                    pieces.append("，")
                    self._skip_space()
                elif environment in {"pmatrix", "bmatrix", "vmatrix"}:
                    pieces.append(", ")
                else:
                    pieces.append(" ")
            else:
                pieces.append(" " if char.isspace() else char)
        if stop:
            raise ValueError("unclosed math group or environment")
        return "".join(pieces)


MENTION_PLACEHOLDER_RE = re.compile(r"\[\[at:((?:(?!\]\])[^\r\n]){1,32})\]\]")

# A backtick fence cannot contain a backtick in its info string.
_FENCE = re.compile(r"(?m)^ {0,3}(?:(?P<ticks>`{3,})[^`\r\n]*|(?P<tildes>~{3,})[^\r\n]*)\r?$")
_PROSE_TOKEN = re.compile(
    r"`+|(?P<protected>" + MENTION_PLACEHOLDER_RE.pattern
    + r"|(?i:https?://)[^\s<>`]+|(?<!\w)[A-Za-z]:\\[^\s<>`]+"
    r"|(?<![\w$])(?:\.{1,2}|~)?/[\w.-]+/[^\s<>`]+)|"
    r"\\[\\$`]|\\[()\[\]]|\$+|[\r\n]"
)
_DELIMITERS = {"$": "$", "$$": "$$", r"\(": r"\)", r"\[": r"\]"}
_CURRENCY_PROSE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?[ \t]+[^\W\d_]{2,}")
_CURRENCY_AMOUNT = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?(?=$|[\s=–—-]|,(?!\d))")
_SPACED_AMOUNT = re.compile(r"[^\S\r\n]+\d")
_MATH_SIGNAL = re.compile(r"\\[A-Za-z]+|[\^_]|(?<=[\w)\]}])\s*=\s*(?=[\w({\[])")


def _can_open(text: str, marker: str, end: int) -> bool:
    return marker in _DELIMITERS and (marker != "$" or end < len(text))


def _can_close(text: str, marker: str, source: str, end: int) -> bool:
    if marker != "$":
        return True
    # A closing dollar may instead start another amount, including a spaced amount.
    if end < len(text) and text[end].isdigit():
        return False
    stripped = source.strip()
    if _SPACED_AMOUNT.match(text, end) and _CURRENCY_AMOUNT.match(stripped):
        return False
    if stripped != source:
        return bool(_MATH_SIGNAL.search(stripped))
    return bool(source) and not _CURRENCY_PROSE.match(source)


def _format_prose(text: str) -> str:
    pieces = []
    copied = pos = 0
    opening = None
    while match := _PROSE_TOKEN.search(text, pos):
        marker = match[0]
        start, pos = match.span()
        if marker.startswith("`"):
            close = re.compile(rf"(?<!`){marker}(?!`)").search(text, pos)
            if close:
                pos = close.end()
                opening = None
            continue
        if match["protected"]:
            opening = None
            continue
        if marker in ("\r", "\n"):
            if opening and opening[0] == "$":
                opening = None
            continue
        if marker not in _DELIMITERS and marker not in _DELIMITERS.values():
            continue
        if opening and _DELIMITERS[opening[0]] == marker:
            _, left, inner = opening
            source = text[inner:start]
            if _can_close(text, marker, source, pos):
                try:
                    converted = _clean(_MathParser(source).expression())
                except (ValueError, RecursionError):
                    converted = ""
                if converted:
                    if marker == "$":
                        if source[0].isspace() and left > 0 and text[left - 1].isalnum():
                            converted = " " + converted
                        if source[-1].isspace() and pos < len(text) and text[pos].isalnum():
                            converted += " "
                    pieces.extend((text[copied:left], converted))
                    copied = pos
                    opening = None
                    continue
        opening = (marker, start, pos) if _can_open(text, marker, pos) else None
    pieces.append(text[copied:])
    return "".join(pieces)


def fenced_code_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield start and end offsets for Markdown fences and their contents."""
    pos = 0
    while fence := _FENCE.search(text, pos):
        marker = fence["ticks"] or fence["tildes"]
        closing = re.compile(rf"(?m)^ {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*\r?$")
        end = closing.search(text, fence.end())
        pos = end.end() if end else len(text)
        yield fence.start(), pos


def format_math_for_chat(text: str) -> str:
    """Convert complete math spans while preserving prose, prices, and Markdown code."""
    if "$" not in text and r"\(" not in text and r"\[" not in text:
        return text

    pieces = []
    pos = 0
    for start, end in fenced_code_spans(text):
        pieces.extend((_format_prose(text[pos:start]), text[start:end]))
        pos = end
    pieces.append(_format_prose(text[pos:]))
    return "".join(pieces)
