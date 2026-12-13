# Serato Playlist Automation
# Ignore-phrases module — strips "noise" suffixes/tags from track titles
# before matching so two rips of the same song with different tags still match.
#
# Phrases are loaded once from {config_dir}/ignore_words.txt (auto-created
# with sensible defaults on first run). The user can edit the file to
# add/remove phrases (e.g. "Lyric Video", "Visualizer", a custom label tag).
#
# Used by:
#   - library_reader.normalize_string()  (track matcher pipeline)
#   - duplicate_finder._dup_norm()       (advanced duplicate clustering)

import os
import re
from typing import List, Optional

from serato_automation.config import get_config_dir

# Default phrases written to ignore_words.txt on first run.
# These are the most common "descriptor" tags appended to digital releases
# that should NOT affect title equality.
_DEFAULT_PHRASES = [
    "Extended Mix",
    "Club Mix",
    "Official Video",
    "Official Audio",
    "Original",
    "Radio Edit",
    "Radio Version",
    "Music Video",
    "Lyric Video",
    "Audio Only",
    "128kbit_AAC",
]

# Module-level cache: loaded once, reused on every strip_ignore_phrases() call.
# None = not yet loaded; List[str] = the phrases (as-is, original case).
_ignore_phrases: Optional[List[str]] = None

# Lazily-built compiled regex (one alternation, case-insensitive). Cached so
# we don't recompile on every call.
_strip_re: Optional[re.Pattern] = None


def _ignore_words_path() -> str:
    """Absolute path to the ignore_words.txt file in the config dir."""
    return os.path.join(get_config_dir(), "ignore_words.txt")


def load_ignore_phrases() -> List[str]:
    """Load ignore phrases from {config_dir}/ignore_words.txt.

    On first call, if the file does not exist, it is created with the default
    phrases (one per line). The loaded list is cached in a module-level
    variable so subsequent calls do not touch the filesystem.

    Returns:
        List of phrases (original case, in file order). Never empty — the
        default list is written if the file is missing or empty.
    """
    global _ignore_phrases, _strip_re
    if _ignore_phrases is not None:
        return _ignore_phrases

    path = _ignore_words_path()
    if not os.path.exists(path):
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(_DEFAULT_PHRASES) + "\n")
        except OSError:
            # Filesystem not writable (e.g. frozen/locked install) — fall back
            # to the in-memory defaults so matching still works.
            _ignore_phrases = list(_DEFAULT_PHRASES)
            _strip_re = _compile_strip_re(_ignore_phrases)
            return _ignore_phrases

    phrases: List[str] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                phrase = line.strip()
                if phrase:
                    phrases.append(phrase)
    except OSError:
        phrases = []

    # If the user emptied the file, fall back to defaults so matching still
    # strips the common tags.
    if not phrases:
        phrases = list(_DEFAULT_PHRASES)

    _ignore_phrases = phrases
    _strip_re = _compile_strip_re(phrases)
    return phrases


def _compile_strip_re(phrases: List[str]) -> re.Pattern:
    """Build a single case-insensitive regex that matches any phrase.

    Phrases are escaped (re.escape) and joined with '|'. Longer phrases are
    sorted first so 'Extended Mix' is tried before 'Mix' (avoids a shorter
    prefix preventing the longer match — though re alternation is leftmost
    not longest, sorting is still a sane ordering).
    """
    if not phrases:
        # Match nothing (but keep a valid compiled pattern).
        return re.compile(r"(?!)")
    escaped = sorted((re.escape(p) for p in phrases), key=len, reverse=True)
    return re.compile("|".join(escaped), re.IGNORECASE)


def strip_ignore_phrases(s: str) -> str:
    """Remove any loaded ignore phrase (case-insensitive substring) from *s*.

    Then collapses runs of whitespace into a single space and strips the
    ends. Safe to call on already-lowercased input (regex is IGNORECASE).

    The phrase list is loaded once (cached at module level) so repeated
    calls are cheap — just one regex sub.
    """
    if not s:
        return ""
    if _strip_re is None:
        load_ignore_phrases()
    assert _strip_re is not None
    s = _strip_re.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s
