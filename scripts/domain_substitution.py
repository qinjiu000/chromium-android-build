#!/usr/bin/env python3
"""Selective domain substitution for the de-Google Chromium build.

Rewrites Google (and a few other vendors') service domains hardcoded in the
Chromium source to dead .qjz9zk domains, so the browser cannot phone home to
them. Based on ungoogled-chromium's domain substitution, with a custom regex
list (patches/ungoogled/domain_regex.list) that EXCLUDES the three Google
services the user keeps: Google Search (www.google.com), Chrome Web Store
(chrome.google.com), and Safe Browsing endpoints (safebrowsing.googleapis.com).
The regexes alone do NOT keep the current Web Store alive: they only exempt
the legacy chrome.google.com host, so chromewebstore.google.com, the CRX
update endpoint (clients2.google.com) and chromewebstore.googleapis.com
would still be rewritten. Those live in exactly the files in
WEBSTORE_EXEMPT_FILES below, which this script skips entirely (hop6 shipped
without that exemption: grey "Add to Chrome", no chrome.webstorePrivate).
scripts/check_webstore_domains.py is the gate that keeps it that way.

IMPORTANT: run this AFTER all patches are applied (patch context lines may
contain Google domains that substitution would rewrite, breaking the patch).

Usage:
    python3 scripts/domain_substitution.py <tree-root> [--dry-run]

  <tree-root>  path to chromium/src
  --dry-run    report what would change without writing

The file list (patches/ungoogled/domain_substitution.list) is ungoogled's
158 file set; files missing from the 159 tree are skipped silently. New files
added in 159 that embed Google domains are not covered — the regexes are a
safety net, not a guarantee; the patches are the primary mechanism.
"""
import argparse
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
REGEX_LIST = HERE / "patches" / "ungoogled" / "domain_regex.list"
FILE_LIST = HERE / "patches" / "ungoogled" / "domain_substitution.list"

# Chrome Web Store is a kept service, but the regexes only exempt the legacy
# chrome.google.com host. The current store (chromewebstore.google.com), its
# CRX update endpoint (clients2.google.com/service/update2/crx) and its API
# (chromewebstore.googleapis.com) live in exactly these files:
# extension_urls.cc defines the URLs (and the IsWebstoreDomain /
# IsWebstoreUpdateUrl checks built on them), and _api_features.json gates
# chrome.webstorePrivate / chrome.management to the store origin. Rewriting
# either kills store install (hop6: grey "Add to Chrome"). File-level
# exemption, not a clients2 regex lookbehind, so no other clients2 endpoint
# in the tree comes back to life. Verified 2026-12-12: neither file embeds
# other Google service endpoints (extension_urls.cc also has sb-ssl /
# safebrowsing origin checks, which are kept anyway). extension_urls.h only
# mentions store URLs in comments; it is exempt too so the comments stay
# readable instead of pointing at dead .qjz9zk domains.
WEBSTORE_EXEMPT_FILES = frozenset({
    "extensions/common/extension_urls.cc",
    "extensions/common/extension_urls.h",
    "extensions/common/api/_api_features.json",
})


def is_skipped(rel, exempt_files=WEBSTORE_EXEMPT_FILES):
    """Whether a listed file is left unsubstituted (see comments above)."""
    if rel in exempt_files:
        return True
    # Structured-metrics codegen validates owner emails; rewriting their
    # domains breaks the build.
    return rel.startswith("tools/metrics/structured/")


def load_regexes(path):
    pairs = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        pattern, replacement = line.split("#", 1)
        pairs.append((re.compile(pattern), replacement))
    return pairs


def apply_regexes(text, pairs):
    """Apply every substitution regex in order; return (new_text, count).

    Shared with scripts/check_webstore_domains.py so the check simulates
    exactly what this script would write, never a drifting copy.
    """
    total = 0
    for pattern, replacement in pairs:
        text, count = pattern.subn(replacement, text)
        total += count
    return text, total


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("tree", help="path to chromium/src")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    tree = Path(args.tree)
    if not (tree / "chrome" / "VERSION").exists():
        print(f"FATAL: {tree} does not look like a chromium/src tree", file=sys.stderr)
        return 2

    pairs = load_regexes(REGEX_LIST)
    files = FILE_LIST.read_text(encoding="utf-8").splitlines()

    changed_files = 0
    total_subs = 0
    missing = 0
    for rel in files:
        rel = rel.strip()
        if not rel:
            continue
        if is_skipped(rel):
            continue
        p = tree / rel
        if not p.is_file():
            missing += 1
            continue
        try:
            data = p.read_bytes()
            text = data.decode("utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        new_text, n = apply_regexes(text, pairs)
        if n:
            total_subs += n
            changed_files += 1
            if not args.dry_run:
                p.write_text(new_text, encoding="utf-8")

    print(f"domain substitution: {changed_files} files changed, "
          f"{total_subs} substitutions, {missing} listed files missing from tree")
    return 0


if __name__ == "__main__":
    sys.exit(main())
