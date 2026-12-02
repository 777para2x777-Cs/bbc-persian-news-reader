"""
tiny-ava - Offline Persian (Farsi) Text to Speech (ONNX, CPU)

Python port of the tiny-ava inference pipeline (demo/worker.js and the Android
PersianTextNormalizer.kt of https://github.com/mallahyari/tiny-ava).

Powered by tiny-ava (Mehdi Allahyari / OncillaAI) - https://huggingface.co/mehdi-hf/tiny-ava
Model weights: CC BY 4.0 - Code: Apache-2.0 - Persian G2P (persian-g2p-tiny): MIT

Unlike Piper (espeak), tiny-ava turns Persian text into phonemes with its own neural
G2P model (ByT5), which knows Persian vowels and the ezafe much better.
Optional diacritics in the text (ـَ ـِ ـُ ـّ) are passed to the G2P and guide the pronunciation.

Model files (in ./tiny_ava_models):
    tiny-ava-v2.onnx, tiny-ava-v2.json, g2p_encoder.onnx, g2p_decoder.onnx, lexicon_en.tsv

Usage:
    engine = TinyAva(models_dir="tiny_ava_models")
    wav_bytes = engine.synthesize_wav(text="سلام، حالِ شما چطور است؟", voice="mana")
"""

import io
import re
import json
import wave
import unicodedata

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from typing import (
    Dict,
    List,
    Final,
    Tuple,
    Optional,
)

import numpy as np
import onnxruntime as ort

from dt_utility import prevent_direct_execution

VERSION: Final[str] = "1.0.0"

ATTRIBUTION: Final[str] = "Powered by tiny-ava (Mehdi Allahyari / OncillaAI)"
ATTRIBUTION_URL: Final[str] = "https://huggingface.co/mehdi-hf/tiny-ava"

# Persian voices of the model (id = index in the config "voices" list); "en_f2" is English only
PERSIAN_VOICES: Final[Dict[str, str]] = {
    "mana": "مانا (زن)",
    "parisa": "پریسا (زن)",
    "voa_man": "مرد",
}

PEAK: Final[float] = 0.99
SENTENCE_GAP_SECONDS: Final[float] = 0.10
MAX_SENTENCE_CHARACTERS: Final[int] = 180
G2P_MAX_LENGTH: Final[int] = 256

# The G2P decoder has no KV cache, so its cost grows with the square of the sentence
# length. Running sentences in parallel threads (4 CPU threads each) was 8x faster than
# one after another in tests (25 s -> 3.2 s for a news summary), with identical output.
THREADS_PER_SESSION: Final[int] = 4
PARALLEL_WORKERS: Final[int] = 8

BOS: Final[str] = "<bos>"
EOS: Final[str] = "<eos>"
SP: Final[str] = "<sp>"
UNK: Final[str] = "<unk>"

PUNCTUATION: Final[str] = ",.?!;:\"'()—…"

# G2P output alphabet ("repr1") -> IPA symbols of the TTS model
REPR1_TO_IPA: Final[Dict[str, str]] = {
    "a": "a", "A": "ɑ", "e": "e", "o": "o", "i": "i", "u": "u",
    "p": "p", "b": "b", "t": "t", "d": "d", "k": "k", "g": "ɡ", "q": "q", "?": "ʔ",
    "f": "f", "v": "v", "s": "s", "z": "z", "S": "ʃ", "Z": "ʒ", ";": "ʒ", "x": "x", "h": "h",
    "C": "tʃ", "j": "dʒ", "m": "m", "n": "n", "l": "l", "r": "r", "y": "j",
}  # fmt: skip

CHAR_MAP: Final[Dict[str, str]] = {
    "ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه",
    "ۀ": "ه", "أ": "ا", "إ": "ا", "ٱ": "ا",
    "ـ": "", "​": "", "‍": "", "﻿": "", " ": " ",
    "،": ",", "؟": "?", "؛": ";", "«": '"', "»": '"',
    "‘": "'", "’": "'", "“": '"', "”": '"', "–": "—", "―": "—",
}  # fmt: skip

# Kept for the G2P: fatha, damma, kasra, shadda. Everything else is removed.
NON_KEEP_DIACRITICS: Final[re.Pattern] = re.compile(r"[ً-ٍْ-ٰٟ]")

EN_LETTERS: Final[Dict[str, str]] = {
    "a": "ˈeɪ", "b": "b ˈiː", "c": "s ˈiː", "d": "d ˈiː", "e": "ˈiː", "f": "ˈɛ f", "g": "dʒ ˈiː",
    "h": "ˈeɪ tʃ", "i": "ˈaɪ", "j": "dʒ ˈeɪ", "k": "k ˈeɪ", "l": "ˈɛ l", "m": "ˈɛ m", "n": "ˈɛ n",
    "o": "ˈoʊ", "p": "p ˈiː", "q": "k j ˈuː", "r": "ˈɑːɹ", "s": "ˈɛ s", "t": "t ˈiː", "u": "j ˈuː",
    "v": "v ˈiː", "w": "d ˈʌ b əl j uː", "x": "ˈɛ k s", "y": "w ˈaɪ", "z": "z ˈiː",
}  # fmt: skip

EN_RULE_LETTERS: Final[Dict[str, str]] = {
    "a": "æ", "b": "b", "c": "k", "d": "d", "e": "ɛ", "f": "f", "g": "ɡ", "h": "h", "i": "ɪ",
    "j": "dʒ", "k": "k", "l": "l", "m": "m", "n": "n", "o": "ɑː", "p": "p", "q": "k", "r": "ɹ",
    "s": "s", "t": "t", "u": "ʌ", "v": "v", "w": "w", "x": "k s", "y": "j", "z": "z",
}  # fmt: skip

EN_RULE_PAIRS: Final[List[Tuple[str, str]]] = [
    ("tion", "ʃ ə n"), ("ch", "tʃ"), ("sh", "ʃ"), ("th", "θ"), ("ph", "f"), ("ng", "ŋ"),
    ("ee", "iː"), ("ea", "iː"), ("oo", "uː"), ("ou", "aʊ"), ("ow", "aʊ"), ("ai", "eɪ"), ("ay", "eɪ"), ("ck", "k"),
]  # fmt: skip

# ---------------------------------------------------------------------------
# Numbers -> Persian words (port of PersianTextNormalizer.kt)
# ---------------------------------------------------------------------------

ONES: Final[List[str]] = ["", "یک", "دو", "سه", "چهار", "پنج", "شش", "هفت", "هشت", "نه"]
TEENS: Final[List[str]] = ["ده", "یازده", "دوازده", "سیزده", "چهارده", "پانزده", "شانزده", "هفده", "هجده", "نوزده"]
TENS: Final[List[str]] = ["", "ده", "بیست", "سی", "چهل", "پنجاه", "شصت", "هفتاد", "هشتاد", "نود"]
HUNDREDS: Final[List[str]] = ["", "صد", "دویست", "سیصد", "چهارصد", "پانصد", "ششصد", "هفتصد", "هشتصد", "نهصد"]
SCALES: Final[List[str]] = ["", "هزار", "میلیون", "میلیارد"]

PERSIAN_DIGITS: Final[Dict[int, str]] = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

TIME_PATTERN: Final[re.Pattern] = re.compile(r"\b(\d{1,2}):(\d{2})\b")
PERCENT_PATTERN: Final[re.Pattern] = re.compile(r"(\d+(?:[./٫]\d+)?)\s*[%٪]")
DECIMAL_PATTERN: Final[re.Pattern] = re.compile(r"\b(\d+)[.٫](\d+)\b")
# Digits are words of their own, also when written next to Persian letters («۲۰۲۶م»)
INTEGER_PATTERN: Final[re.Pattern] = re.compile(r"(?<!\d)\d+(?:,\d{3})*(?!\d)")


def three_digits_to_persian(number: int) -> str:
    hundreds, rest = divmod(number, 100)
    parts: List[str] = []

    if hundreds:
        parts.append(HUNDREDS[hundreds])

    if 10 <= rest <= 19:
        parts.append(TEENS[rest - 10])
    else:
        tens, ones = divmod(rest, 10)
        if tens:
            parts.append(TENS[tens])
        if ones:
            parts.append(ONES[ones])

    return " و ".join(parts)


def int_to_persian(number: int) -> str:
    """Integer -> Persian words (e.g. 2026 -> «دو هزار و بیست و شش»)."""

    if number == 0:
        return "صفر"

    if number < 0:
        return "منفی " + int_to_persian(-number)

    if number >= 1_000_000_000_000:
        return " ".join(ONES[int(digit)] or "صفر" for digit in str(number))

    parts: List[str] = []
    scale_index: int = 0

    while number > 0:
        number, chunk = divmod(number, 1000)
        if chunk:
            label: str = SCALES[scale_index]
            if not label:
                parts.append(three_digits_to_persian(chunk))
            elif chunk == 1 and scale_index == 1:
                parts.append("هزار")
            else:
                parts.append(f"{three_digits_to_persian(chunk)} {label}")
        scale_index += 1

    return " و ".join(reversed(parts))


def convert_numbers_to_persian(text: str) -> str:
    """Write numbers, clock times, percentages, and decimals as Persian words."""

    text = text.translate(PERSIAN_DIGITS)

    def time_words(match: re.Match) -> str:
        hours, minutes = int(match.group(1)), int(match.group(2))
        if hours > 24 or minutes > 59:
            return match.group(0)
        return int_to_persian(hours) if minutes == 0 else f"{int_to_persian(hours)} و {int_to_persian(minutes)} دقیقه"

    def decimal_words(integer: str, fraction: str) -> str:
        return f"{int_to_persian(int(integer))} ممیز {int_to_persian(int(fraction))}"

    def percent_words(match: re.Match) -> str:
        number: str = match.group(1).replace("٫", ".").replace("/", ".")
        if "." in number:
            return decimal_words(*number.split(".")[:2]) + " درصد"
        return int_to_persian(int(number)) + " درصد"

    text = TIME_PATTERN.sub(time_words, text)
    text = PERCENT_PATTERN.sub(percent_words, text)
    text = DECIMAL_PATTERN.sub(lambda match: decimal_words(match.group(1), match.group(2)), text)
    text = INTEGER_PATTERN.sub(lambda match: " " + int_to_persian(int(match.group(0).replace(",", ""))) + " ", text)

    return text


# ---------------------------------------------------------------------------
# Text normalization and splitting
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """Normalize Persian text for the G2P (keeps ـَ ـِ ـُ ـّ, converts numbers to words)."""

    text = unicodedata.normalize("NFC", text)

    # Ezafe after a final silent «ه» written as «هٔ» (the «ٔ» is removed below): keep it as a kasra
    text = text.replace("هٔ", "هِ")

    text = convert_numbers_to_persian(text)
    text = "".join(CHAR_MAP.get(character, character) for character in text)
    text = NON_KEEP_DIACRITICS.sub("", text)
    text = re.sub(r"\.{3,}", "…", text)
    text = re.sub(r"-{2,}|\s-\s", "—", text)
    text = re.sub(r"‌+", "‌", text)
    text = re.sub(r"\s+‌|‌\s+", " ", text)

    return re.sub(r"\s+", " ", text).strip()


def split_sentences(text: str) -> List[str]:
    """Split text into sentences; long sentences are split at commas (or in half)."""

    cleaned: str = re.sub(r"[\s﻿]+", " ", text).strip()
    if not cleaned:
        return []

    sentences: List[str] = []

    for part in re.split(r"(?<=[.!؟?…])[\"')\]»]?\s+", cleaned):
        part = part.strip()
        if not re.search(r"\w", part):
            continue

        if len(part) <= MAX_SENTENCE_CHARACTERS:
            sentences.append(part)
            continue

        clauses: List[str] = [clause for clause in re.split(r"(?<=[،,؛;:—])\s+", part) if clause.strip()]
        if len(clauses) > 1:
            sentences.extend(clauses)
        else:
            words: List[str] = part.split(" ")
            half: int = (len(words) + 1) // 2
            sentences.extend([" ".join(words[:half]), " ".join(words[half:])])

    return sentences


def ensure_terminal_mark(text: str) -> str:
    text = text.strip()
    return text if not text or text[-1] in ".!؟?…،,;؛:" else text + "."


def split_punctuation_chunks(text: str) -> List[Tuple[bool, str]]:
    """Split a sentence into (is_punctuation, text) pieces."""

    pieces: List[Tuple[bool, str]] = []
    start: int = 0

    for index, character in enumerate(text):
        if character not in PUNCTUATION:
            continue

        previous: str = text[index - 1] if index > 0 else ""
        following: str = text[index + 1] if index + 1 < len(text) else ""

        if character == "'" and re.match(r"[A-Za-z0-9]", previous) and re.match(r"[A-Za-z0-9]", following):
            continue
        if character in ".,:" and previous.isdigit() and following.isdigit():
            continue

        segment: str = text[start:index].strip()
        if segment:
            pieces.append((False, segment))
        pieces.append((True, character))
        start = index + 1

    tail: str = text[start:].strip()
    if tail:
        pieces.append((False, tail))

    return pieces


def split_language_spans(piece: str) -> List[Tuple[str, str]]:
    """Split a piece into Persian ("fa") and English ("en") spans."""

    has_persian: bool = bool(re.search(r"[؀-ۿ]", piece))
    has_english: bool = bool(re.search(r"[A-Za-z]", piece))

    if not (has_persian and has_english):
        return [("en" if has_english else "fa", piece)]

    spans: List[Tuple[str, str]] = []
    current: Optional[str] = None
    buffer: List[str] = []

    for token in piece.split():
        if re.search(r"[؀-ۿ]", token):
            language = "fa"
        elif re.search(r"[A-Za-z]", token):
            language = "en"
        else:
            language = current or "fa"

        if current and language != current:
            spans.append((current, " ".join(buffer)))
            buffer = []

        current = language
        buffer.append(token)

    if buffer and current:
        spans.append((current, " ".join(buffer)))

    return spans


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class TinyAva:
    """tiny-ava v2 offline TTS: Persian G2P (ByT5, ONNX) + acoustic model (ONNX), 24 kHz."""

    def __init__(self, models_dir: str) -> None:
        directory = Path(models_dir)

        config: Dict = json.loads((directory / "tiny-ava-v2.json").read_text(encoding="utf-8"))

        self.sample_rate: int = config["sample_rate"]
        self.voices: List[str] = config["voices"]
        self.symbols: List[str] = config["symbols"]
        self.symbol_to_id: Dict[str, int] = {symbol: index for index, symbol in enumerate(self.symbols)}
        self.phone_set = set(self.symbols[17:])
        self.vowels = set(self.symbols[46:])

        options = ort.SessionOptions()
        options.log_severity_level = 3
        options.intra_op_num_threads = THREADS_PER_SESSION

        def load(name: str) -> ort.InferenceSession:
            return ort.InferenceSession(str(directory / name), sess_options=options, providers=["CPUExecutionProvider"])

        self.g2p_encoder = load("g2p_encoder.onnx")
        self.g2p_decoder = load("g2p_decoder.onnx")
        self.tts = load("tiny-ava-v2.onnx")

        self.english_lexicon: Dict[str, str] = {}
        for line in (directory / "lexicon_en.tsv").read_text(encoding="utf-8").splitlines():
            word, _, phonemes = line.partition("\t")
            if word and phonemes:
                self.english_lexicon[word] = phonemes.strip()

    # ---------- Persian G2P ----------

    def persian_g2p(self, text: str) -> str:
        """Persian text -> G2P "repr1" string (e.g. «کتابِ من» -> "ketAb-e man"); greedy decoding."""

        input_ids = np.array([[byte + 3 for byte in text.encode("utf-8")] + [1]], dtype=np.int64)
        attention_mask = np.ones_like(input_ids)

        hidden = self.g2p_encoder.run(
            ["encoder_hidden_states"],
            {"input_ids": input_ids, "attention_mask": attention_mask},
        )[0]

        decoder_ids: List[int] = [0]

        for _ in range(G2P_MAX_LENGTH):
            logits = self.g2p_decoder.run(
                ["logits"],
                {
                    "decoder_input_ids": np.array([decoder_ids], dtype=np.int64),
                    "encoder_hidden_states": hidden,
                    "encoder_attention_mask": attention_mask,
                },
            )[0]

            best: int = int(np.argmax(logits[0, -1]))
            if best == 1:  # end of sequence
                break
            decoder_ids.append(best)

        return bytes(token - 3 for token in decoder_ids[1:] if 3 <= token <= 258).decode("utf-8", errors="ignore").strip()

    def repr1_to_words(self, repr1: str) -> List[List[Tuple[str, int]]]:
        """G2P output -> words of (IPA phoneme, stress level)."""

        words: List[List[Tuple[str, int]]] = []

        for raw_word in repr1.split():
            ezafe: str = ""
            stem: str = raw_word

            if raw_word.endswith("-ye") and len(raw_word) > 3:
                stem, ezafe = raw_word[:-3], "ye"
            elif raw_word.endswith("-e") and len(raw_word) > 2:
                stem, ezafe = raw_word[:-2], "e"

            stem = stem.replace("-", "")
            if len(stem) >= 2 and stem[0] == "?" and stem[1] in "aAeoiu":
                stem = stem[1:]

            phones: List[List] = []
            index: int = 0
            while index < len(stem):
                if stem[index : index + 2] == "zh":
                    phones.append(["ʒ", 0])
                    index += 2
                    continue
                ipa: Optional[str] = REPR1_TO_IPA.get(stem[index])
                if ipa:
                    phones.append([ipa, 0])
                index += 1

            # Persian stress: on the last vowel of the word
            for phone in reversed(phones):
                if phone[0] in self.vowels:
                    phone[1] = 1
                    break

            for character in ezafe:
                ipa = REPR1_TO_IPA.get(character)
                if ipa:
                    phones.append([ipa, 2 if ipa in self.vowels else 0])

            if phones:
                words.append([(phone[0], phone[1]) for phone in phones])

        return words

    # ---------- English words inside Persian text (BBC, NHS, ...) ----------

    @staticmethod
    def english_rules(word: str) -> str:
        output: List[str] = []
        index: int = 0
        while index < len(word):
            for pair, phones in EN_RULE_PAIRS:
                if word.startswith(pair, index):
                    output.append(phones)
                    index += len(pair)
                    break
            else:
                if word[index] in EN_RULE_LETTERS:
                    output.append(EN_RULE_LETTERS[word[index]])
                index += 1
        return " ".join(output)

    def english_to_words(self, span: str) -> List[List[Tuple[str, int]]]:
        words: List[List[Tuple[str, int]]] = []
        spaced: str = re.sub(r"([a-z])([A-Z])", r"\1 \2", span)

        for match in re.finditer(r"[A-Za-z]+(?:'[A-Za-z]+)?", spaced):
            word: str = match.group(0)
            lower: str = word.lower()
            phonemes: Optional[str] = self.english_lexicon.get(lower)

            if not phonemes:
                is_acronym: bool = 2 <= len(word) <= 4 and word.isupper()
                if is_acronym or word in ("AI", "UI", "UX", "ID", "OS", "TV", "PC", "OK", "FT"):
                    phonemes = " ".join(EN_LETTERS[character] for character in lower if character in EN_LETTERS)
                elif lower.endswith("s") and lower[:-1] in self.english_lexicon:
                    phonemes = self.english_lexicon[lower[:-1]] + " z"
                else:
                    phonemes = self.english_rules(word=lower)

            units: List[Tuple[str, int]] = []
            for unit in phonemes.split():
                level: int = 0
                if unit.startswith("ˈ"):
                    level, unit = 1, unit[1:]
                elif unit.startswith("ˌ"):
                    level, unit = 2, unit[1:]
                if unit in self.phone_set:
                    units.append((unit, level))

            if units:
                words.append(units)

        return words

    # ---------- Sentence -> tokens -> audio ----------

    @staticmethod
    def split_sentence(sentence: str) -> List[Tuple[str, str]]:
        """Sentence -> pieces: ("punct", mark), ("fa", Persian span), or ("en", English span)."""

        pieces: List[Tuple[str, str]] = []

        for is_punctuation, value in split_punctuation_chunks(normalize_text(ensure_terminal_mark(sentence))):
            if is_punctuation:
                pieces.append(("punct", value))
            else:
                pieces.extend(split_language_spans(value))

        return pieces

    def phonemize_sentence(
        self,
        pieces: List[Tuple[str, str]],
        persian_g2p: Dict[str, str],
    ) -> Optional[Tuple[List[str], List[int]]]:
        """Sentence pieces -> (symbols, stress levels), or None if nothing pronounceable."""

        symbols: List[str] = [BOS]
        stress: List[int] = [0]

        for kind, value in pieces:
            if kind == "punct":
                if symbols[-1] != value and value in self.symbol_to_id:
                    symbols.append(value)
                    stress.append(0)
                continue

            if kind == "fa":
                words = self.repr1_to_words(persian_g2p[value])
            else:
                words = self.english_to_words(value)

            for word in words:
                if symbols[-1] in self.phone_set or symbols[-1] == UNK:
                    symbols.append(SP)
                    stress.append(0)
                for phone, level in word:
                    known: bool = phone in self.phone_set
                    symbols.append(phone if known else UNK)
                    stress.append(level if known else 0)

        symbols.append(EOS)
        stress.append(0)

        if not any(symbol in self.phone_set for symbol in symbols):
            return None

        return symbols, stress

    def synthesize(self, text: str, voice: str = "mana", speed: float = 1.0) -> np.ndarray:
        """Text -> audio samples (float32, 24 kHz)."""

        voice_id: int = self.voices.index(voice) if voice in self.voices else 0
        gap = np.zeros(int(self.sample_rate * SENTENCE_GAP_SECONDS), dtype=np.float32)

        sentences: List[List[Tuple[str, str]]] = [self.split_sentence(sentence) for sentence in split_sentences(text)]

        # G2P for all Persian spans in parallel (longest first, so the slowest start first)
        spans: List[str] = sorted(
            {value for pieces in sentences for kind, value in pieces if kind == "fa"},
            key=len,
            reverse=True,
        )

        with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as executor:
            persian_g2p: Dict[str, str] = dict(zip(spans, executor.map(self.persian_g2p, spans)))

            phonemized_sentences = [
                self.phonemize_sentence(pieces=pieces, persian_g2p=persian_g2p) for pieces in sentences
            ]

            waves: List[np.ndarray] = list(
                executor.map(
                    lambda phonemized: self.acoustic_model(phonemized=phonemized, voice_id=voice_id, speed=speed),
                    [phonemized for phonemized in phonemized_sentences if phonemized is not None],
                )
            )

        with_gaps: List[np.ndarray] = []
        for wave_part in waves:
            if with_gaps:
                with_gaps.append(gap)
            with_gaps.append(wave_part)

        return np.concatenate(with_gaps) if with_gaps else np.zeros(0, dtype=np.float32)

    def acoustic_model(self, phonemized: Tuple[List[str], List[int]], voice_id: int, speed: float) -> np.ndarray:
        """Phoneme symbols + stress -> audio samples of one sentence."""

        symbols, stress = phonemized

        audio = self.tts.run(
            ["audio"],
            {
                "tokens": np.array([[self.symbol_to_id[symbol] for symbol in symbols]], dtype=np.int64),
                "stress": np.array([stress], dtype=np.int64),
                "voice": np.array([voice_id], dtype=np.int64),
                "speed": np.array([speed], dtype=np.float32),
                "pitch_shift": np.array([0.0], dtype=np.float32),
                "pitch_range": np.array([1.05], dtype=np.float32),
            },
        )[0].reshape(-1).astype(np.float32)

        peak: float = float(np.max(np.abs(audio))) if audio.size else 0.0
        if peak > PEAK:
            audio = audio * (PEAK / peak)

        return audio

    def synthesize_wav(self, text: str, voice: str = "mana", speed: float = 1.0) -> bytes:
        """Text -> WAV file bytes (16-bit mono, 24 kHz)."""

        samples = self.synthesize(text=text, voice=voice, speed=speed)

        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(self.sample_rate)
            wav_file.writeframes((np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16).tobytes())

        return buffer.getvalue()


if __name__ == "__main__":
    prevent_direct_execution()
