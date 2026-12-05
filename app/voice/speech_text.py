"""Prepare the audible copy without editing chat history."""
import re
import unicodedata
from app.voice.runtime import AudioError

_CODE = re.compile(r"(?ms)^\s*(?:\x60{3,}|~{3,}).*?(?:^\s*(?:\x60{3,}|~{3,})[ \t]*$|\Z)")
_PRIVATE_TAG = re.compile(r"<\s*(/?)\s*(pensamento|think|reasoning|analysis|tool_call|tool_result)(?=\s|/?>|\Z)[^>]*(?:>|\Z)", re.I)
_ABBREVIATIONS = {"sr.", "sra.", "dr.", "dra.", "prof.", "etc.", "ex.", "p.ex.", "av.", "nº.", "vs."}
_TERMINATORS = frozenset(".!?。！？")
_QUOTE = frozenset('”’"\'）】」』)]')
_MONTHS = ["", "janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
           "setembro", "outubro", "novembro", "dezembro"]


def strip_private_blocks(text: str) -> str:
    parts, hidden, start = [], [], 0
    for match in _PRIVATE_TAG.finditer(text):
        if not hidden:
            parts.append(text[start:match.start()])
        closing, name = match[1], match[2].lower()
        if closing:
            if hidden and hidden[-1] == name:
                hidden.pop()
        elif not match[0].endswith("/>"):
            hidden.append(name)
        start = match.end()
    if not hidden:
        parts.append(text[start:])
    return " ".join(parts)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = strip_private_blocks(text)
    text = _CODE.sub("\nCódigo disponível na resposta escrita.\n", text)
    text = re.sub(r"(?m)^[ \t]*(?:#{1,6}\s+|>\s*|[-*+]\s+)", "", text)
    text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"(?:https?://|www\.)[^\s<>()]+", lambda m: "link na resposta escrita" + ("." if m[0].endswith(".") else ""), text)
    text = re.sub(r"\x60[^\x60\n]+\x60", lambda m: m[0][1:-1] if re.fullmatch(r"\x60[\w .-]{1,40}\x60", m[0]) else "trecho técnico", text)
    text = re.sub(r"(?<=\d)\s*\*\s*(?=\d)", " vezes ", text)
    text = re.sub(r"[*_~]{1,3}", "", text)
    def date(match):
        day, month, year = map(int, match.groups())
        return f"{day} de {_MONTHS[month]} de {year}" if 1 <= day <= 31 and 1 <= month <= 12 else match[0]
    text = re.sub(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)", date, text)
    def currency(match):
        whole, fraction = match.group(1), match.group(2)
        reais = "real" if whole == "1" else "reais"
        cents = int(fraction or 0)
        return f"{whole.replace('.', '')} {reais}" + (f" e {cents} centavo" + ("s" if cents != 1 else "") if cents else "")
    text = re.sub(r"R\$\s*(\d+(?:\.\d{3})*)(?:,(\d{2}))?", currency, text)
    text = re.sub(r"(?<=\d)[ \u00a0]*%", " por cento", text)
    text = re.sub(r"(?<!\w)Sr\.(?=\s)", "senhor", text, flags=re.I)
    text = re.sub(r"(?<!\w)Sra\.(?=\s)", "senhora", text, flags=re.I)
    text = re.sub(r"(?m)^\s*\|?[\s|:-]+\|[\s|:-]*$", "", text)
    text = text.replace("|", " ")
    text = re.sub(r"(?m)^\s*[-=_]{3,}\s*$", "", text)
    text = re.sub(r"(?m)^\s*\d+[.)]\s+(?=\S)", "", text)
    text = "".join(" " if unicodedata.category(c) in {"So", "Sk"} else c for c in text)
    text = "".join(c if c in "\n\t" or unicodedata.category(c)[0] != "C" else " " for c in text)
    return re.sub(r"\s+", " ", text).strip()


def _sentence_ends(text, *, final):
    start, i = 0, 0
    while i < len(text):
        char = text[i]
        if char not in _TERMINATORS:
            i += 1
            continue
        if char == ".":
            if re.fullmatch(r"\s*\d+", text[start:i]) and i + 1 < len(text) and text[i + 1].isspace():
                i += 1
                continue
            if i and i + 1 < len(text) and text[i - 1].isdigit() and text[i + 1].isdigit():
                i += 1
                continue
            word = re.search(r"[\w.]+$", text[start:i + 1])
            if word and (word[0].casefold() in _ABBREVIATIONS or re.fullmatch(r"(?:[A-Za-z]\.)+", word[0])):
                i += 1
                continue
        end = i + 1
        while end < len(text) and (text[end] in _TERMINATORS or text[end] in _QUOTE):
            end += 1
        if (end < len(text) and (char in "。！？" or text[end].isspace())) or (final and end == len(text)):
            yield end
            start = end
        i = end


def streaming_boundary(text):
    # Mask complete markup without changing character offsets. Incomplete
    # markup stays buffered until its closing delimiter arrives.
    chars = list(text)
    index = 0
    while index < len(text):
        tail = text[index:]
        private = _PRIVATE_TAG.match(text, index)
        if private and not private[1] and not private[0].endswith("/>"):
            close = re.search(r"</\s*" + re.escape(private[2]) + r"\s*>", text[private.end():], re.I)
            if not close:
                break
            end = private.end() + close.end()
        elif text.startswith(("```", "~~~"), index):
            marker = text[index:index+3]
            end_marker = text.find(marker, index+3)
            if end_marker < 0:
                break
            end = end_marker + 3
        elif text[index] == "`":
            end_marker = text.find("`", index+1)
            if end_marker < 0:
                break
            end = end_marker + 1
        elif text[index] == "[":
            match = re.match(r"\[[^\]\n]*\](?:\([^\n)]*\))?", tail)
            if not match or (match.end() < len(tail) and tail[match.end()] == "("):
                break
            end = index + match.end()
        elif text[index] == "<":
            end_marker = text.find(">", index+1)
            if end_marker < 0:
                break
            end = end_marker + 1
        elif re.match(r"(?:https?://|www\.)", tail):
            match = re.search(r"\s", tail)
            if not match:
                break
            end = index + match.start()
        else:
            index += 1
            continue
        chars[index:end] = " " * (end-index)
        index = end
    plain = "".join(chars[:index])
    # A full stop after a digit can still become a decimal when the next token arrives.
    final = index == len(text) and not re.search(r"\d\.$", plain)
    end = next(_sentence_ends(plain, final=final), 0)
    return end or (max(0, plain.rfind(" ", 160, 250)) if len(plain) >= 250 else 0)


def sentences(text: str, limit: int = 1000) -> list[str]:
    """Respect punctuation, decimal separators, initials and Japanese closing marks."""
    parts, start = [], 0
    for end in _sentence_ends(text, final=True):
        parts.append(text[start:end].strip())
        start = end
    if text[start:].strip():
        parts.append(text[start:].strip())
    result = []
    for part in parts:
        while len(part) > limit:
            boundary = max(part.rfind(" ", 0, limit), part.rfind("、", 0, limit) + 1)
            if boundary <= 0:
                raise AudioError("text_segment_too_long", "Há um trecho longo sem espaços que não pode ser falado.")
            result.append(part[:boundary].strip())
            part = part[boundary:].strip()
        if part:
            result.append(part)
    return result


def valid_transcription(text):
    if not isinstance(text, str):
        return None
    value = unicodedata.normalize("NFC", text).strip()
    if not value or len(value) > 12000 or not any(c.isalnum() for c in value):
        return None
    if any(unicodedata.category(c) == "Cc" and c not in "\r\n\t" for c in value):
        return None
    if value.casefold() in {"[silêncio]", "[inaudível]", "[music]", "[música]", "(silêncio)", "[blank_audio]"}:
        return None
    return value


def is_japanese(text):
    letters = [c for c in text if c.isalpha()]
    japanese = sum(bool(re.match(r"[\u3040-\u30ff\u3400-\u9fff]", c)) for c in letters)
    return bool(letters) and japanese / len(letters) >= .35
