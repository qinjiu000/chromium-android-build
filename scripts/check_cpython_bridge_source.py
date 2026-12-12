#!/usr/bin/env python3
"""Shallow (pre-build) gate for the CPython BrowserBridge JNI contract.

Usage: check_cpython_bridge_source.py <chromium-source-root>

Run after the cpython patches are applied. BrowserBridge has no Java
callers -- only FindClass/GetStaticMethodID string lookups in
python_bridge.cc -- so without @UsedByReflection on the class and each
method, R8 shrinks it away entirely (hop6: class absent from the dex).

Checks, failing closed (exit 1, every problem printed) on any mismatch:
  * the UsedByReflection import;
  * exactly 7 @UsedByReflection("python_bridge.cc") annotations in code
    (comments are stripped first, so prose cannot satisfy the count),
    one on the class and one immediately before each of the six public
    static methods, and no other public static methods;
  * the six C++ get_method(name, signature) literal pairs exactly match
    the descriptors derived from the Java declarations;
  * the FindClass target and the getRunningActivities() fallback (the
    console is its own launcher activity) are present.

This only catches hand slips in the source. It does NOT prove what R8
keeps; scripts/check_browser_bridge_dex.py on the built APK is the real
gate, and a device test is the final evidence.
"""

import re
import sys
from pathlib import Path

JAVA_REL = (
    "chrome/android/java/src/org/chromium/chrome/browser/cpython/"
    "BrowserBridge.java"
)
CPP_REL = "chrome/android/cpython/python_bridge.cc"
ANNOTATION = '@UsedByReflection("python_bridge.cc")'
EXPECTED_METHODS = {
    "listTabs",
    "currentTab",
    "openTab",
    "closeTab",
    "navigate",
    "evalJs",
}
# Only the types this bridge may use; anything else fails closed rather
# than guessing a descriptor.
DESCRIPTORS = {
    "String": "Ljava/lang/String;",
    "int": "I",
    "boolean": "Z",
    "void": "V",
}


def strip_comments(text):
    """Remove // and /* */ comments, preserving string/char literals."""
    out = []
    i, n = 0, len(text)
    while i < n:
        pair = text[i : i + 2]
        if pair == "//":
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif pair == "/*":
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError("unterminated block comment")
            out.append(" ")
            i = end + 2
        elif text[i] in "\"'":
            quote, j = text[i], i + 1
            while j < n and text[j] != quote:
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                raise ValueError("unterminated string/char literal")
            out.append(text[i : j + 1])
            i = j + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def main():
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    root = Path(sys.argv[1])
    errors = []
    sources = {}
    for rel in (JAVA_REL, CPP_REL):
        try:
            sources[rel] = strip_comments((root / rel).read_text())
        except (OSError, ValueError) as exc:
            errors.append(f"{rel}: cannot read/parse: {exc}")
    if errors:
        for e in errors:
            print(f"FAIL: {e}", file=sys.stderr)
        return 1
    java, cpp = sources[JAVA_REL], sources[CPP_REL]

    if "import org.chromium.build.annotations.UsedByReflection;" not in java:
        errors.append("BrowserBridge.java: missing UsedByReflection import")

    count = java.count(ANNOTATION)
    if count != 7:
        errors.append(
            f"BrowserBridge.java: {count} {ANNOTATION} in code, expected 7"
            " (1 class + 6 methods)"
        )
    if not re.search(
        re.escape(ANNOTATION)
        + r"\s+@NullMarked\s+public\s+final\s+class\s+BrowserBridge\b",
        java,
    ):
        errors.append(
            "BrowserBridge.java: class annotation not immediately before"
            " @NullMarked public final class BrowserBridge"
        )

    # Every public static method declaration, with any annotation directly
    # in front of it.
    decl_re = re.compile(
        r"(?P<ann>" + re.escape(ANNOTATION) + r"\s+)?"
        r"public\s+static\s+(?P<ret>\w+)\s+(?P<name>\w+)\s*"
        r"\((?P<params>[^)]*)\)\s*\{"
    )
    derived = {}
    seen = set()
    for m in decl_re.finditer(java):
        name = m.group("name")
        if name in seen:
            errors.append(f"BrowserBridge.java: duplicate method {name}")
            continue
        seen.add(name)
        if not m.group("ann"):
            errors.append(f"BrowserBridge.java: {name} lacks {ANNOTATION}")
        types = []
        params = m.group("params").strip()
        if params:
            for param in params.split(","):
                parts = param.split()
                # Drop parameter annotations/modifiers; type is second-last
                # token ("String url", "@Nullable String url", "final int x").
                types.append(parts[-2] if len(parts) >= 2 else param.strip())
        unknown = [t for t in types + [m.group("ret")] if t not in DESCRIPTORS]
        if unknown:
            errors.append(
                f"BrowserBridge.java: {name} uses unmapped type(s) {unknown};"
                " extend DESCRIPTORS deliberately"
            )
            continue
        derived[name] = (
            "("
            + "".join(DESCRIPTORS[t] for t in types)
            + ")"
            + DESCRIPTORS[m.group("ret")]
        )
    if seen != EXPECTED_METHODS:
        errors.append(
            f"BrowserBridge.java: public static methods {sorted(seen)},"
            f" expected {sorted(EXPECTED_METHODS)}"
        )

    if 'FindClass("org/chromium/chrome/browser/cpython/BrowserBridge")' not in cpp:
        errors.append("python_bridge.cc: FindClass BrowserBridge target not found")
    if "ApplicationStatus.getRunningActivities()" not in java:
        errors.append(
            "BrowserBridge.java: getRunningActivities() fallback missing"
            " (console-in-front case)"
        )

    pairs = re.findall(r'get_method\(\s*"(\w+)"\s*,\s*"([^"]+)"\s*\)', cpp)
    if len(pairs) != len(set(pairs)):
        errors.append(f"python_bridge.cc: duplicate get_method pairs {pairs}")
    cpp_methods = dict(pairs)
    if len(pairs) != 6 or cpp_methods != derived:
        errors.append(
            f"JNI mismatch: C++ get_method {cpp_methods} != Java-derived"
            f" {derived}"
        )

    if errors:
        for e in errors:
            print(f"FAIL: {e}", file=sys.stderr)
        return 1
    print(
        "PASS: BrowserBridge keep annotations (1+6), C++/Java signatures,"
        " FindClass target and running-activity fallback all present"
        " (source only; dex gate still required)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
