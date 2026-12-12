#!/usr/bin/env python3
"""Fail if domain substitution would kill the Chrome Web Store.

Hop6 lesson (2026-12-12): the domain regexes only exempt the legacy
chrome.google.com host, so substitution rewrote chromewebstore.google.com,
clients2.google.com/service/update2/crx and chromewebstore.googleapis.com
to dead .qjz9zk domains. _api_features.json then gated
chrome.webstorePrivate / chrome.management to an origin that does not
exist and extension_urls.cc pointed the CRX download at a dead host --
grey "Add to Chrome" on the phone, with every build gate green. The fix
is the file-level exemption in domain_substitution.py
(WEBSTORE_EXEMPT_FILES); this check is what stops it regressing.

Assertions, on the text substitution would leave behind:
  * extension_urls.cc still contains the store, CRX update, store API and
    legacy store URLs;
  * _api_features.json still has >= 2 https://chromewebstore.google.com/*
    origin matches (webstorePrivate and management);
  * no exempt file contains a substituted-domain marker (9oo91e/qjz9zk);
  * the two desktop-UA files (adapted-159-webstore-desktop-ua.patch, which
    hardcodes store host literals) are NOT in domain_substitution.list --
    if a list refresh ever adds them, the literals would be rewritten and
    the UA forcing would silently stop matching anything;
  * both desktop-UA files actually contain the executable UA-forcing rule
    (https + chromewebstore.google.com / chrome.google.com + /webstore
    path, bound to desktop_mode |= in C++ and to `return true` in Java).
    Audit gap 2026-12-12: this check used to never read those files, so a
    tree with the UA patch dropped from the series passed. Comments cannot
    satisfy these assertions; a missing UA file is an error (exit 2).

The verify pipeline only dry-runs substitution, so by default this
simulates it in memory, reusing domain_substitution.py's own regexes,
skip rule and apply function (no drifting copy). --already-substituted
checks a tree the real substitution has already rewritten.

Usage:
    python3 scripts/check_webstore_domains.py <tree-root>
    python3 scripts/check_webstore_domains.py <tree-root> --already-substituted
    python3 scripts/check_webstore_domains.py --self-test

Exit: 0 PASS, 1 FAIL (store domains would not survive),
      2 error (missing/unreadable file -- loud failure, never a silent pass).
"""

import argparse
import re
import sys
import tempfile
from pathlib import Path

# CI calls this by path from another cwd; make the sibling import work.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import domain_substitution as ds

EXTENSION_URLS_CC = "extensions/common/extension_urls.cc"
EXTENSION_URLS_H = "extensions/common/extension_urls.h"
API_FEATURES = "extensions/common/api/_api_features.json"
CHECKED_FILES = (EXTENSION_URLS_CC, EXTENSION_URLS_H, API_FEATURES)

REQUIRED_IN_CC = (
    "chromewebstore.google.com",
    "clients2.google.com/service/update2/crx",
    "chromewebstore.googleapis.com",
    "chrome.google.com/webstore",
)
STORE_ORIGIN_MATCH = "https://chromewebstore.google.com/*"
# qjz9zk as well as 9oo91e: every dead domain the regexes produce ends in
# it, so it also catches a marker the google rules alone would miss.
SUBSTITUTION_MARKERS = ("9oo91e", "qjz9zk")

# Files whose hardcoded store host literals must never be substituted.
DESKTOP_UA_FILES = (
    "chrome/browser/content_settings/"
    "request_desktop_site_web_contents_observer_android.cc",
    "chrome/browser/ui/android/desktop_site/java/src/org/chromium/chrome/"
    "browser/desktop_site/DesktopSiteUtils.java",
)


def code_without_comments(source):
    """Remove C++/Java comments while preserving string and char literals.

    Simple state machine, enough for the two UA files (no raw strings or
    text blocks in either; the only apostrophes upstream are in comments,
    which are entered before the apostrophe is seen).
    """
    chars = list(source)
    state = "code"
    index = 0
    while index < len(source):
        char = source[index]
        next_char = source[index + 1] if index + 1 < len(source) else ""
        if state == "line_comment":
            if char == "\n":
                state = "code"
            else:
                chars[index] = " "
        elif state == "block_comment":
            if char == "*" and next_char == "/":
                chars[index] = chars[index + 1] = " "
                state = "code"
                index += 1
            elif char != "\n":
                chars[index] = " "
        elif state in ("string", "char"):
            if char == "\\":
                index += 1
            elif (state == "string" and char == '"') or (
                state == "char" and char == "'"
            ):
                state = "code"
        elif char == "/" and next_char == "/":
            chars[index] = chars[index + 1] = " "
            state = "line_comment"
            index += 1
        elif char == "/" and next_char == "*":
            chars[index] = chars[index + 1] = " "
            state = "block_comment"
            index += 1
        elif char == '"':
            state = "string"
        elif char == "'":
            state = "char"
        index += 1
    return "".join(chars)


def _matching_delimiter(source, start, opening, closing):
    """Matching delimiter index, ignoring delimiters inside literals."""
    depth = 0
    quote = None
    index = start
    while index < len(source):
        char = source[index]
        if quote is not None:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    raise ValueError(f"unmatched {opening!r}")


def _block_after(code, close_paren):
    """(start, end) of the { } block after a condition, or None."""
    start = close_paren + 1
    while start < len(code) and code[start].isspace():
        start += 1
    if start >= len(code) or code[start] != "{":
        return None
    return start, _matching_delimiter(code, start, "{", "}")


def has_cpp_store_forcing_rule(code):
    """Store https/host/path checks and desktop_mode |= in one expression.

    Literals verbatim from adapted-159-webstore-desktop-ua.patch;
    whitespace-tolerant so clang-format rewraps do not false-fail.
    """
    patterns = (
        r"url\s*\.\s*SchemeIs\s*\(\s*url::kHttpsScheme\s*\)",
        r'host\s*==\s*"chromewebstore\.google\.com"',
        r'host\s*==\s*"chrome\.google\.com"',
        r'path\s*==\s*"/webstore"',
        r'base::StartsWith\s*\(\s*path\s*,\s*"/webstore/"\s*\)',
    )
    return any(
        all(re.search(pattern, expression) for pattern in patterns)
        for expression in re.findall(
            r"\bdesktop_mode\s*\|=\s*([^;]+);", code, flags=re.DOTALL)
    )


def has_java_store_forcing_rule(code):
    """Https guard whose nested host/path if returns true (patch shape)."""
    https = re.compile(
        r'"https"\s*\.\s*equals\s*\(\s*url\s*\.\s*getScheme\s*\(\s*\)\s*\)')
    store_patterns = (
        r'"chromewebstore\.google\.com"\s*\.\s*equals\s*\(\s*host\s*\)',
        r'"chrome\.google\.com"\s*\.\s*equals\s*\(\s*host\s*\)',
        r'"/webstore"\s*\.\s*equals\s*\(\s*path\s*\)',
        r'path\s*\.\s*startsWith\s*\(\s*"/webstore/"\s*\)',
    )
    for outer in re.finditer(r"\bif\s*\(", code):
        outer_open = code.find("(", outer.start(), outer.end())
        outer_close = _matching_delimiter(code, outer_open, "(", ")")
        if not https.search(code[outer_open + 1 : outer_close]):
            continue
        body = _block_after(code, outer_close)
        if body is None:
            continue
        body_open, body_close = body
        for inner in re.finditer(r"\bif\s*\(", code[body_open + 1 : body_close]):
            inner_start = body_open + 1 + inner.start()
            inner_open = code.find("(", inner_start, body_close)
            inner_close = _matching_delimiter(code, inner_open, "(", ")")
            if not all(
                re.search(pattern, code[inner_open + 1 : inner_close])
                for pattern in store_patterns
            ):
                continue
            inner_body = _block_after(code, inner_close)
            if inner_body is not None and re.search(
                r"\breturn\s+true\s*;",
                code[inner_body[0] + 1 : inner_body[1]],
            ):
                return True
    return False


def check_desktop_ua_file(rel, text):
    code = code_without_comments(text)
    try:
        present = (
            has_cpp_store_forcing_rule(code)
            if rel.endswith(".cc")
            else has_java_store_forcing_rule(code)
        )
    except ValueError:
        present = False  # unparseable is a loud failure, never a pass
    if present:
        return []
    return [f"{rel}: missing executable https/host/path desktop-UA "
            "forcing rule (adapted-159-webstore-desktop-ua.patch dropped "
            "or its store literals changed?)"]


class CheckError(Exception):
    """The check could not run (missing/unreadable input) -- never a pass."""


def read_utf8(path):
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise CheckError(f"missing required file: {path}") from exc
    except UnicodeDecodeError as exc:
        raise CheckError(f"required file is not UTF-8: {path}") from exc
    except OSError as exc:
        raise CheckError(f"cannot read required file {path}: {exc}") from exc


def load_listed_files():
    return frozenset(
        rel.strip()
        for rel in read_utf8(ds.FILE_LIST).splitlines()
        if rel.strip()
    )


def check_tree(tree, already_substituted=False, pairs=None, listed=None,
               exempt_files=None):
    """Return a list of failure strings (empty = pass).

    pairs/listed/exempt_files are injectable only so --self-test can
    reproduce the known-bad hop6 state; real runs take them from
    domain_substitution.py and the lists on disk.
    """
    tree = Path(tree)
    if pairs is None:
        pairs = ds.load_regexes(ds.REGEX_LIST)
    if listed is None:
        listed = load_listed_files()
    if exempt_files is None:
        exempt_files = ds.WEBSTORE_EXEMPT_FILES

    failures = []

    # The exemption must cover exactly the files checked here; if someone
    # edits one side only, say so instead of checking the wrong set.
    if frozenset(CHECKED_FILES) != frozenset(exempt_files):
        failures.append(
            "WEBSTORE_EXEMPT_FILES "
            f"{sorted(exempt_files)} != files this check asserts on "
            f"{sorted(CHECKED_FILES)}")

    for rel in DESKTOP_UA_FILES:
        if rel in listed and not ds.is_skipped(rel, exempt_files):
            failures.append(
                f"{rel}: in domain_substitution.list and not exempt -- "
                "its Chrome Web Store host literals would be rewritten")

    # The UA patch itself must be in the tree: missing file = CheckError,
    # missing/mangled forcing literals = failure. Read raw (not simulated):
    # a listed UA file already fails above, and --already-substituted trees
    # would show the dead literals here.
    for rel in DESKTOP_UA_FILES:
        failures.extend(check_desktop_ua_file(rel, read_utf8(tree / rel)))

    texts = {}
    for rel in CHECKED_FILES:
        text = read_utf8(tree / rel)
        # Mirror the real loop: only listed, non-skipped files are rewritten.
        if (not already_substituted and rel in listed
                and not ds.is_skipped(rel, exempt_files)):
            text, _ = ds.apply_regexes(text, pairs)
        texts[rel] = text

    for domain in REQUIRED_IN_CC:
        if domain not in texts[EXTENSION_URLS_CC]:
            failures.append(f"{EXTENSION_URLS_CC}: missing {domain}")

    matches = texts[API_FEATURES].count(STORE_ORIGIN_MATCH)
    if matches < 2:
        failures.append(
            f"{API_FEATURES}: {matches} x {STORE_ORIGIN_MATCH}, expected "
            ">= 2 (webstorePrivate and management origin matches)")

    for rel, text in texts.items():
        for marker in SUBSTITUTION_MARKERS:
            if marker in text:
                failures.append(
                    f"{rel}: contains substituted-domain marker {marker!r}")

    return failures


def run_self_test():
    """Positive and negative controls; raise if the check itself is broken.

    (a) hop6 state -- exemption removed -- must be caught;
    (b) fixed state must pass;
    (c) an already-substituted bad tree must be caught by the domain
        assertions themselves;
    (d) a missing file is an error, never a pass;
    (e) a desktop-UA file appearing in the substitution list must be caught;
    (f) each desktop-UA half with its forcing rule mangled, comment-only,
        or the file missing must be caught (UA patch dropped from series).
    """
    good = {
        EXTENSION_URLS_CC: "\n".join(
            f'const char k[] = "https://{d}";' for d in (
                "chrome.google.com/webstore",
                "chromewebstore.google.com/",
                "clients2.google.com/service/update2/crx",
                "chromewebstore.googleapis.com/",
            )) + "\n",
        EXTENSION_URLS_H: "// e.g. http://www.google.com, and\n"
                          "// https://chromewebstore.googleapis.com/\n",
        API_FEATURES: f'{{"matches": ["{STORE_ORIGIN_MATCH}"]}}\n' * 2,
        # Verbatim forcing rules from adapted-159-webstore-desktop-ua.patch.
        DESKTOP_UA_FILES[0]: """
            desktop_mode |=
                url.SchemeIs(url::kHttpsScheme) &&
                (host == "chromewebstore.google.com" ||
                 (host == "chrome.google.com" &&
                  (path == "/webstore" ||
                   base::StartsWith(path, "/webstore/"))));
        """,
        DESKTOP_UA_FILES[1]: """
            if (url != null && "https".equals(url.getScheme())) {
                String host = url.getHost();
                String path = url.getPath();
                if ("chromewebstore.google.com".equals(host)
                        || ("chrome.google.com".equals(host)
                                && ("/webstore".equals(path)
                                        || path.startsWith("/webstore/")))) {
                    return true;
                }
            }
        """,
    }
    pairs = ds.load_regexes(ds.REGEX_LIST)
    listed = frozenset(CHECKED_FILES)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def write_tree(texts):
            for rel, text in texts.items():
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")

        write_tree(good)
        bad = check_tree(root, pairs=pairs, listed=listed,
                         exempt_files=frozenset())
        # Not just "some failure": the domain assertions themselves must
        # fire, not only the exempt-set mismatch guard.
        if not any("missing" in f or "marker" in f for f in bad):
            raise RuntimeError(
                f"(a) exemption removed, domain assertions silent: {bad}")
        failures = check_tree(root, pairs=pairs, listed=listed)
        if failures:
            raise RuntimeError(f"(b) fixed state failed: {failures}")
        for ua_rel in DESKTOP_UA_FILES:
            if not any(
                ua_rel in failure and "in domain_substitution.list" in failure
                for failure in check_tree(
                    root, pairs=pairs, listed=listed | {ua_rel})
            ):
                raise RuntimeError(
                    f"(e) listed desktop-UA file was not caught: {ua_rel}")

        # (f) UA patch dropped/mangled: each half independently, plus a
        # comment-only copy of the rule, plus a missing UA file.
        mangled_samples = (
            (DESKTOP_UA_FILES[0], '"chromewebstore.google.com"',
             '"chromewebstore.example.com"'),
            (DESKTOP_UA_FILES[1], '"https".equals(url.getScheme())',
             '"http".equals(url.getScheme())'),
            (DESKTOP_UA_FILES[1], 'path.startsWith("/webstore/")',
             'path.startsWith("/store/")'),
        )
        for rel, original, mangled in mangled_samples:
            sample = dict(good)
            assert original in sample[rel]
            sample[rel] = sample[rel].replace(original, mangled, 1)
            write_tree(sample)
            if not any(failure.startswith(rel + ":")
                       for failure in check_tree(root, pairs=pairs,
                                                 listed=listed)):
                raise RuntimeError(
                    f"(f) mangled desktop-UA rule passed: {rel} {original}")
        sample = dict(good)
        sample[DESKTOP_UA_FILES[0]] = (
            "/*" + good[DESKTOP_UA_FILES[0]] + "*/\n")
        write_tree(sample)
        if not any(failure.startswith(DESKTOP_UA_FILES[0] + ":")
                   for failure in check_tree(root, pairs=pairs, listed=listed)):
            raise RuntimeError("(f) comment-only desktop-UA rule passed")
        write_tree(good)
        (root / DESKTOP_UA_FILES[1]).unlink()
        try:
            check_tree(root, pairs=pairs, listed=listed)
        except CheckError:
            pass
        else:
            raise RuntimeError("(f) missing desktop-UA file was not an error")

        # (c) What the real substitution wrote in hop6, via its own regexes.
        # Only the checked domain files: UA stays good so this proves the
        # domain assertions fire, not the UA ones.
        write_tree(good)
        write_tree({rel: ds.apply_regexes(text, pairs)[0]
                    for rel, text in good.items() if rel in CHECKED_FILES})
        if not any(
            rel in failure
            for rel in (EXTENSION_URLS_CC, API_FEATURES)
            for failure in check_tree(root, already_substituted=True,
                                      pairs=pairs, listed=listed)
        ):
            raise RuntimeError("(c) substituted bad tree but check passed")

        try:
            check_tree(root / "does-not-exist", pairs=pairs, listed=listed)
        except CheckError:
            pass
        else:
            raise RuntimeError("(d) missing file was not an error")


def main():
    ap = argparse.ArgumentParser(
        description="Verify Chrome Web Store domains survive "
                    "domain substitution")
    ap.add_argument("tree", nargs="?", help="path to chromium/src")
    ap.add_argument("--already-substituted", action="store_true",
                    help="tree was already rewritten; do not simulate")
    ap.add_argument("--self-test", action="store_true",
                    help="run known-bad/fixed controls and exit")
    args = ap.parse_args()

    if args.self_test:
        try:
            run_self_test()
        except Exception as exc:  # a broken check must stop the pipeline
            print(f"WEBSTORE CHECK ERROR: self-test failed: {exc}",
                  file=sys.stderr)
            return 2
        print("WEBSTORE CHECK SELF-TEST: PASS "
              "(bad domain/UA states caught, fixed state passes)")
        return 0

    if args.tree is None:
        print("WEBSTORE CHECK ERROR: tree root required "
              "(or use --self-test)", file=sys.stderr)
        return 2
    if not (Path(args.tree) / "chrome" / "VERSION").exists():
        print(f"WEBSTORE CHECK ERROR: {args.tree} does not look like a "
              "chromium/src tree", file=sys.stderr)
        return 2

    try:
        failures = check_tree(args.tree,
                              already_substituted=args.already_substituted)
    except CheckError as exc:
        print(f"WEBSTORE CHECK ERROR: {exc}", file=sys.stderr)
        return 2

    if failures:
        print("WEBSTORE CHECK: FAIL -- Chrome Web Store domains would not "
              "survive domain substitution:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1
    mode = "already-substituted tree" if args.already_substituted \
        else "in-memory substitution simulation"
    print(f"WEBSTORE CHECK: PASS ({mode}; store/CRX/API domains intact, "
          "no dead-domain markers, desktop-UA forcing present "
          "and unlisted)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
