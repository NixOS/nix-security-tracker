"""
Version strings, of packages in Nixpkgs and of the bounds in CVE records, in a form that can be compared.
"""

import re
from dataclasses import dataclass

from univers.versions import DebianVersion, InvalidVersion

_WILDCARD = re.compile(r"\.[*xX]$")
_HASH = re.compile(r"^(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}$")
# Pre-release markers, written any way upstreams write them:
# 1.0.0-beta-2, -rc-1, -RC1, -Beta1, 7.5.0-preview.2, 1.0.0b1, 1.0.0a3, 2.0.0-M1 (Maven milestone), 1.50.0-next.0, 1.0-SNAPSHOT.
# They are rewritten to `~marker.N`, which Debian ordering sorts before the release.
_PRE_RELEASE = re.compile(
    r"(?<=[\d.])[-._~]?"
    r"(alpha|beta|preview|pre|rc|dev|canary|nightly|next|snapshot|milestone|m(?=\d)|a(?=\d)|b(?=\d))"
    r"[-._]?(\d*)(?=$|[-._+~]|[a-z])",
    re.IGNORECASE,
)
# Maven release qualifiers, equal to the release.
_RELEASE_QUALIFIER = re.compile(r"[.-](final|release|ga)$", re.IGNORECASE)
# Snapshot versions in Nixpkgs: `1.2-unstable-2026-01-02`, `0+unstable20260101`, `0.0.0+rev=abc`, `20260101-git`.
_SNAPSHOT = re.compile(r"^(?P<base>.*?)[-+.]?(?:unstable|git|rev)(?:[-+=._].*|\d.*)?$")
# Decorations of a package version that do not change which release it is.
_PACKAGE_NEUTRAL = re.compile(r"(?:(?<=\d)esr|\+.*)$")
# The grammar of a version bound: a digit, then version characters, no spaces.
_BOUND = re.compile(r"^\d[0-9A-Za-z.+~:_-]*$")
# Words that may follow a version without changing its meaning (`9.1.0.37 LTS`, `9.3.5.1 CD`).
_BENIGN_WORDS = frozenset({"lts", "cd", "fips", "ga", "stable", "release", "final"})
# Words that turn a version into a range, or a list; such a string is not a bound.
_RANGE_WORDS = re.compile(
    r"\b(?:earlier|prior|before|older|below|lower|later|after|newer|above|higher|through|thru"
    r"|until|including|inclusive|since|onwards?|up|less|greater|all|and|or|to)\b|[<>=,]",
    re.IGNORECASE,
)
_CORE = re.compile(r"^\d+(?:\.\d+)*")


def is_wildcard(text: str) -> bool:
    """Whether a bound stands for a whole series, as `6.1.*` and `6.1.x` do"""
    return _WILDCARD.search(text) is not None


def strip_wildcard(text: str) -> str:
    return _WILDCARD.sub("", text)


def is_commit(text: str) -> bool:
    return _HASH.match(text) is not None


def leading_numbers(text: str) -> list[int] | None:
    """The numbers a version starts with: 11, 7 and 8 for `11.7.8-rc1`"""
    m = _CORE.match(text)
    return [int(n) for n in m.group().split(".")] if m else None


@dataclass(frozen=True)
class Ver:
    """
    A version reduced to what comparisons need.

    `debian` is the Debian ordering of its canonical `text`, with trailing `.0` components dropped and pre-release markers as `~`.
    `core` is its leading numbers.
    `kind` says what follows them: "" for nothing, "pre" for a pre-release, "letter" for letters only as in OpenSSL's `1.1.1w` and `1.1.1zj`, "rev" for a `-N` revision, "post" for `p1` or `.post2`, or "other".
    """

    text: str
    debian: DebianVersion
    core: str
    kind: str


def _canonical_core(core: str) -> str:
    parts = core.split(".")
    while len(parts) > 1 and int(parts[-1]) == 0:
        parts.pop()
    return ".".join(parts)


def _suffix_kind(rest: str) -> str:
    if not rest:
        return ""
    if rest.startswith("~"):
        return "pre"
    if re.fullmatch(r"[a-z]+", rest, re.IGNORECASE):
        return "letter"
    if re.match(r"-\d", rest):
        return "rev"
    if re.fullmatch(r"(?:\.?post|p|pl)\d+", rest, re.IGNORECASE):
        return "post"
    return "other"


def _ver(text: str) -> Ver | None:
    """A `Ver` from text that already passed the bound grammar."""
    if not text or not text[0].isdigit() or _HASH.match(text):
        return None
    cleaned = _RELEASE_QUALIFIER.sub("", text.replace("_", "."))
    cleaned = _PRE_RELEASE.sub(
        lambda m: f"~{m.group(1).lower()}" + (f".{m.group(2)}" if m.group(2) else ""),
        cleaned,
    )
    m = _CORE.match(cleaned)
    if m is None:
        return None
    core = _canonical_core(m.group())
    rest = cleaned[m.end() :]
    # Drop trailing zeros only where the ordering cannot change.
    # `1.0.0.post0` must stay below 1.4, which `1.post0` would not be.
    canonical = (core if rest[:1] in ("", "~", "-") else m.group()) + rest
    try:
        # The attrs-generated constructor is invisible to pyright.
        debian = DebianVersion(canonical)  # pyright: ignore [reportCallIssue]
    except InvalidVersion:
        return None
    return Ver(text=canonical, debian=debian, core=core, kind=_suffix_kind(rest))


def compare_versions(a: Ver, b: Ver) -> int | None:
    """
    -1, 0 or 1, or None when the order cannot be told.

    That is the case for the same numbers with different kinds of suffix, as `2.1.5-1` and `2.1.5`, `9.8p1` and `9.8`, `1.2.3-envoy` and `1.2.3`.
    It depends on what the suffix means to that upstream.
    """
    if (
        a.core == b.core
        and a.kind != b.kind
        and not {a.kind, b.kind} <= {"", "pre", "letter"}
    ):
        return None
    return (a.debian > b.debian) - (a.debian < b.debian)


@dataclass(frozen=True)
class PackageVersion:
    """
    The version of a package in Nixpkgs.
    A snapshot is an unreleased commit after the release `base`, at an unknown distance.
    """

    text: str
    base: Ver
    snapshot: bool = False


def _strip_prefix(text: str) -> str:
    return re.sub(r"^(?:v|ver\.?\s*)(?=\d)", "", text.strip(), flags=re.IGNORECASE)


def parse_package_version(version: str | None) -> PackageVersion | None:
    """The version of a package in Nixpkgs, as in its derivation name, or None if it can't be compared"""
    if not version or not version.strip() or _HASH.match(version.strip()):
        return None
    text = _strip_prefix(version)
    snapshot = False
    if m := _SNAPSHOT.match(text):
        text, snapshot = m.group("base").rstrip("-+._") or "0", True
    text = _PACKAGE_NEUTRAL.sub("", text)
    if not _BOUND.match(text):
        return None
    base = _ver(text)
    if base is None:
        return None
    return PackageVersion(text=version, base=base, snapshot=snapshot)


def bound_text(text: str) -> str | None:
    """
    The version in a bound, or None if it is not a plain version.

    Not plain is anything with words that make a range or a list (`1.50.5 or earlier`, `5.36.00.00 or later`, `1.46.1, 1.45.5`), with attached parentheses as in Cisco's `11.5(1)`, or with other words after the version.
    A version followed by a harmless word (`9.1.0.37 LTS`) or by a note in parentheses without such words (`14.7.48855 (Windows)`) is accepted.
    """
    t = _strip_prefix(text)
    if m := re.match(r"^(.*?)\s+\(([^()]*)\)$", t):
        if _RANGE_WORDS.search(m.group(2)):
            return None
        t = m.group(1)
    head, *tail = t.split() or [""]
    if any(w.lower() not in _BENIGN_WORDS for w in tail):
        return None
    if not _BOUND.match(head):
        return None
    return head


def parse_bound(text: str) -> Ver | None:
    """A plain version from a CVE record, None for anything else. For wildcards see `wildcard_ceiling`."""
    head = bound_text(text)
    return _ver(head) if head is not None else None


def wildcard_ceiling(text: str) -> Ver | None:
    """`6.1.*` -> the least version above the whole 6.1 series (`6.2~`)."""
    prefix = _strip_prefix(_WILDCARD.sub("", text.strip()))
    m = re.match(r"^(.*?)(\d+)$", prefix)
    if not m or not _BOUND.match(prefix):
        return None
    return _ver(f"{m.group(1)}{int(m.group(2)) + 1}~")
