# Serato Playlist Automation
# Advanced duplicate finder — substring-based title clustering.
#
# Two tracks are duplicates when one track's normalised title is a SUBSTRING
# (contiguous) of the other's. The accordion title is that shared string — by
# construction it is literally FOUND IN the song titles of every member.
#
# This replaces the old "longest segment" rule (which was nonsense: it split on
# ' - ' and tie-broke on STRING LENGTH, so the artist 'adonis fr' could become
# the 'longest' segment of a track whose song title had the same token count,
# then united 20 different Adonis FR songs into one bogus group).
#
# Validation (rule 2): after clustering, the accordion title (the shortest
# normalised title in the cluster) MUST be a substring of EVERY member's title.
# If it is not, the cluster is a transitivity artefact (A⊆B and C⊆B united A
# and C even though they share nothing) and is discarded.
#
# Step 1 (artist-name exclusion, kept): if the accordion title matches the
# artist of any member, the group is artist-keyed, not song-keyed -> skip.

from collections import defaultdict
import re
import unicodedata
from typing import Dict, List, Tuple

from .library_reader import LibraryTrack, normalize_string, repair_mojibake
from .ignore_words import strip_ignore_phrases

import logging
logger = logging.getLogger("serato.dupfinder")

MIN_TOKENS = 1  # was 2 — single-word titles like "Infinity" must be able to cluster
_PAREN_RE = re.compile(r"\s*\([^)]*\)")
_PARENS_RE = re.compile(r"[()]")


# Strip 'ft.', 'feat.', 'featuring' and everything after them — the featuring
# artist is NOT part of the song title for duplicate-matching purposes.
# E.g. 'Smack That ft. Eminem' -> 'Smack That', 'Titanium feat. Sia' -> 'Titanium'
_FEAT_RE = re.compile(
    r"\s+(?:ft|feat|featuring|f\.?)\.?\s+.+$",
    re.IGNORECASE,
)


def _dup_norm(s: str) -> str:
    """Normalise a title for duplicate matching.

    Lowercase, repair mojibake, strip accents, underscores -> spaces, remove
    dashes (so 'On My Mind - Diplo' -> 'on my mind diplo'), and ALWAYS strip
    parentheticals ('(MK Remix)', '(128kbit_AAC)', '(Official Video)', '(v2)').
    Also strip 'ft.'/'feat.'/'featuring' and everything after them — the
    featuring artist is not part of the song title for duplicate matching.
    Consistent stripping is required so two rips of the same song with DIFFERENT
    parenthetical tags still normalise to the same string.
    """
    s = s.lower()
    try:
        s = repair_mojibake(s)
    except Exception:
        pass
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    # Strip featuring before dash replacement so 'Title ft. Artist - Remix'
    # becomes 'Title' (not 'Title Artist Remix').
    s = _FEAT_RE.sub("", s)
    s = s.replace("_", " ").replace("-", " ")
    s = _PAREN_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Strip ignore phrases (Extended Mix, Club Mix, …) so two rips with
    # different release tags cluster together.
    s = strip_ignore_phrases(s)
    return s


_TOKEN_CLEAN_RE = re.compile(r"^[^a-z0-9]+|[^a-z0-9]+$")


def _tokens(s: str) -> List[str]:
    """Split into tokens, stripping leading/trailing punctuation so 'niky,'
    and 'niky' match as the same token (needed for the inverted index to find
    candidate pairs across titles with different punctuation)."""
    return [_TOKEN_CLEAN_RE.sub("", t) for t in s.split() if re.search(r"[a-z0-9]", t)]


def _segments_normalized(raw_title: str) -> set:
    """Split a RAW title on '-' and normalise each segment.

    Returns the set of normalised segment strings (parentheticals stripped,
    accents/mojibake repaired, lowercased). Used by rule 3: the accordion
    string must EXACTLY equal one of these segments in every member's title.
    """
    segs = set()
    for part in (raw_title or "").split("-"):
        s = _dup_norm(part)
        if s:
            segs.add(s)
    return segs


_VERSION_RE = re.compile(r"\(\s*v\s*\d+\s*\)", re.IGNORECASE)

# A version tag is the word 'instr' OR 'v' followed by digits (v1, v2, ... v99).
# Matched case-insensitively on word boundaries so 'v1' inside '(v1)' or
# '(v8 pippo)' hits, but 'pippo' (no version word) does not.
_VERSION_TAG_RE = re.compile(r"\b(?:instr|v\d+)\b", re.IGNORECASE)


def _is_versioned_title(raw_title: str) -> bool:
    """True if the title has a parenthetical that contains a version tag.

    Version tags (case-insensitive, word-bounded inside the parentheses):
      'instr'            — e.g. 'Song (instr)'
      'v1', 'v2', ...    — e.g. 'Song (v1)', 'Song (v2)'

    The tag may be accompanied by other text inside the SAME parens:
      'Song (v8 pippo)'  -> versioned (contains 'v8')
      'Song (pippo v2)'  -> versioned (contains 'v2')
      'Song (pippo)'     -> NOT versioned (no version word)
      'Song (Official Video)' -> NOT versioned

    Only parentheticals are scanned, so a bare 'v1' in the title body (outside
    parens) does NOT count — the version marker must be a tagged suffix.
    """
    if not raw_title:
        return False
    for paren in re.finditer(r"\([^)]*\)", raw_title):
        inner = paren.group()[1:-1]  # strip the ( )
        if _VERSION_TAG_RE.search(inner):
            return True
    return False


def _is_versioned_group(raw_titles: List[str]) -> bool:
    """A group is 'versioned duplicates' when EVERY member is a versioned
    title — i.e. each member carries a version tag (instr, v1, v2, ...) in a
    parenthetical. Such groups are intentional versions (the user deliberately
    kept multiple rips), not real duplicates.

    ALL-members rule (per the user's spec):
      [(v1), (v2), (v3)]            -> versioned  (all carry a tag)
      [(v1), (v2), (v3), (pippo)]   -> NOT versioned (pippo has no tag) ->
                                      the whole group shows as normal dups
      [(v1), (v2), (v3), (v8 pippo)]-> versioned  (v8 pippo carries v8)

    The clustering already guarantees every member normalises to the same song
    title (parentheticals stripped), so we do NOT need to re-check title
    equality here — only the presence of a version tag on every member.
    """
    if not raw_titles:
        return False
    return all(_is_versioned_title(rt or "") for rt in raw_titles)


def find_advanced_duplicates(
    tracks: List[LibraryTrack],
    min_similarity: int = 75,
    versioned_filter: str = "non_versioned",
) -> List[Dict]:
    """Cluster *tracks* whose normalised title is a substring of another's.

    Returns groups with >= 2 members, each::
        { "representative_title": str, "count": int,
          "tracks": [(LibraryTrack, int)] }

    *versioned_filter* controls which clusters are emitted:
      "non_versioned"  — only groups that are NOT all-versioned (default).
                         Intentional version sets (every member tagged v1/v2/
                         instr/...) are hidden; real duplicates are shown.
      "all"            — every cluster (versioned + non-versioned).
      "versioned"      — only all-versioned clusters (the intentional
                         version sets), so the user can review/curate them.
    """
    # Backward compat: accept the old bool show_versioned if a bool is passed.
    if isinstance(versioned_filter, bool):
        versioned_filter = "all" if versioned_filter else "non_versioned"
    # 1) Normalise each title; keep tracks with a >=2-token normalised title.
    items: List[Tuple[LibraryTrack, str]] = []  # (track, norm_title)
    for t in tracks:
        raw = (t.title or "").strip()
        if not raw:
            continue
        nt = _dup_norm(raw)
        if nt and len(_tokens(nt)) >= MIN_TOKENS:
            items.append((t, nt))
    n = len(items)
    if n < 2:
        return []

    # 2) Inverted index: token -> tracks whose norm_title CONTAINS that token.
    #    A substring must share every token with the superset, so we block on
    #    the RAREST token of each track's title to find candidate supersets.
    #    Precompute the dash-segment set for every track ONCE (was recomputed
    #    per candidate pair — O(N·R·S) with redundant _dup_norm calls).
    inv: Dict[str, List[int]] = defaultdict(list)
    segs_cache: List[set] = []
    for i, (t, nt) in enumerate(items):
        for tok in set(_tokens(nt)):
            inv[tok].append(i)
        segs_cache.append(_segments_normalized(t.title))

    # 3) Union-find; union i and j when norm_title(i) is a substring of
    #    norm_title(j) or vice versa (contiguous substring, Python 'in').
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for i in range(n):
        si = items[i][1]
        sitoks = _tokens(si)
        if not sitoks:
            continue
        # Collect candidates from ALL tokens (not just the rarest). The
        # rarest-token optimization missed pairs when the rarest token was
        # unique to the track (e.g. 'tutte' only in track 1 → track 2 was
        # never a candidate). Now we deduplicate by j so each pair is checked
        # at most once.
        seen_js: Set[int] = set()
        sitoks_sorted = sorted(set(sitoks), key=lambda t: len(inv.get(t, [])))
        for tok in sitoks_sorted:
            for j in inv.get(tok, []):
                if j == i or j in seen_js:
                    continue
                seen_js.add(j)
                nj = items[j][1]
                if si == nj:
                    union(i, j)  # identical normalised titles
                    continue
                # Determine shorter / longer normalised title.
                if len(si) <= len(nj):
                    short_norm, long_idx = si, j
                else:
                    short_norm, long_idx = nj, i
                if short_norm in segs_cache[long_idx]:
                    union(i, j)
                    continue
                # Rule 4: shared dash-segment — two tracks share a common
                # dash-segment (the song title) but neither full norm is a
                # substring of the other. EXCLUDE segments that are FRAGMENTS
                # of the artist name (e.g. 'blink' from artist 'blink-182' →
                # the dash in the artist name splits it into 'blink' + '182',
                # which are artist fragments, not song titles). A segment that
                # EQUALS the full artist (e.g. 'tt le girlz' = artist
                # 'TT LE GIRLZ') is KEPT — the user manages those manually.
                common_segs = segs_cache[i] & segs_cache[j]
                # Build artist norms for both tracks to filter fragments.
                pair_artists = {
                    _dup_norm(items[i][0].artist or ""),
                    _dup_norm(items[j][0].artist or ""),
                }
                pair_artists.discard("")
                meaningful = {
                    s for s in common_segs
                    if len(s) >= 4
                    and not any(s in a for a in pair_artists)
                }
                if meaningful:
                    union(i, j)

    # 4) Build clusters (>= 2 members).
    clusters: Dict[int, List[int]] = defaultdict(list)
    for i in range(n):
        clusters[find(i)].append(i)

    groups: List[Dict] = []
    for members in clusters.values():
        if len(members) < 2:
            continue
        # Find the best rep_norm (the accordion title):
        # 1. If the shortest full norm is a substring of every member → use it
        #    (existing behavior: 'On My Mind' ⊆ 'On My Mind - Diplo').
        # 2. If NOT (e.g. 'Happier - Breathe Carolina Remix' vs 'Happier - REESE
        #    Remix' — neither is a substring of the other), find the LONGEST
        #    shared dash-segment (e.g. 'happier') and use that as rep_norm.
        members_by_len = sorted(members, key=lambda m: len(items[m][1]))
        rep_norm = items[members_by_len[0]][1]

        # Try the shortest-full-norm approach first.
        if not all(rep_norm in items[m][1] for m in members):
            # Shortest norm is NOT a substring of every member → try finding
            # a shared segment instead (Rule 4 clusters).
            shared = set(segs_cache[members[0]])
            for m in members[1:]:
                shared &= segs_cache[m]
            # Filter out segments that are FRAGMENTS of any member's artist
            # (e.g. 'blink' from artist 'blink-182'). A segment that EQUALS
            # the artist is kept (user manages those manually).
            all_artist_norms = {
                _dup_norm(items[m][0].artist or "") for m in members
            }
            all_artist_norms.discard("")
            meaningful = [
                s for s in shared
                if len(s) >= 4
                and not any(s in a for a in all_artist_norms)
            ]
            if not meaningful:
                continue  # no meaningful common segment → discard
            rep_norm = max(meaningful, key=len)
            # Validate: rep_norm must be a substring of every member's full norm.
            if not all(rep_norm in items[m][1] for m in members):
                continue

        # Rule 3 — exact-segment match: rep_norm must be an EXACT dash-segment
        # of EVERY member's title (or equal to the member's full norm).
        # EXCEPTION: when a member's full normalized title EQUALS rep_norm,
        # skip the segment check (identical titles).
        def _segment_ok(m):
            if rep_norm == items[m][1]:
                return True  # identical normalized titles — always OK
            return rep_norm in segs_cache[m]
        if not all(_segment_ok(m) for m in members):
            continue

        # NOTE: the artist-name exclusion was REMOVED. The previous code skipped
        # groups where the accordion title matched a member's artist tag (e.g.
        # 'TT LE GIRLZ' as both the segment and the artist). But the user wants
        # to see ALL duplicates, even when the shared segment is the artist name
        # — they handle different-artist cases manually by versioning (v0 + type).
        # The artist exclusion was causing legitimate duplicates to be hidden.

        # Display title: if rep_norm was set from a shared segment (Rule 4),
        # use rep_norm directly as the accordion title — NOT the full raw
        # track title. This makes it obvious WHAT the shared string is.
        # E.g. shared segment 'chuck willis' -> accordion title 'chuck willis',
        # NOT '1957 HITS ARCHIVE: C. C. Rider - Chuck Willis'.
        shortest_norm = items[members_by_len[0]][1]
        rep = min(members, key=lambda m: len(items[m][1]))
        if rep_norm != shortest_norm:
            # Rule 4 cluster — rep_norm IS the shared segment.
            rep_title = rep_norm
        else:
            # Substring/identical cluster — use the raw title (stripped).
            rep_raw = items[rep][0].title or ""
            rep_title = _PAREN_RE.sub("", rep_raw).strip() or rep_raw or rep_norm

        members_scored: List[Tuple[LibraryTrack, int]] = []
        for m in members:
            t = items[m][0]
            if m == rep:
                score = 100
            elif items[m][1] == rep_norm:
                score = 100
            else:
                score = 95
            members_scored.append((t, score))
        members_scored.sort(key=lambda x: -x[1])

        # Versioned-duplicates filter (3-way):
        #   "non_versioned" -> skip all-versioned groups (default: hide
        #                      intentional version sets, show real dups).
        #   "all"           -> keep every group.
        #   "versioned"     -> skip NON-versioned groups (show only the
        #                      intentional version sets, for curation).
        if versioned_filter != "all":
            member_raws = [items[m][0].title or "" for m in members]
            is_ver = _is_versioned_group(member_raws)
            if versioned_filter == "non_versioned" and is_ver:
                continue
            if versioned_filter == "versioned" and not is_ver:
                continue

        groups.append({
            "representative_title": rep_title,
            "count": len(members_scored),
            "tracks": members_scored,
        })

    groups.sort(key=lambda g: (-g["count"], g["representative_title"].lower()))
    logger.info("Duplicati avanzati: %d gruppi su %d tracce analizzate",
                len(groups), n)
    return groups
