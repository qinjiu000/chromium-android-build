#!/usr/bin/env python3
"""Static checks for the phone extensions toolbar and crash-log patch."""

import re
import sys
from pathlib import Path


def java_code_only(source):
    """Mask Java comments and literals while preserving source offsets."""
    masked = list(source)
    state = "code"
    index = 0
    while index < len(source):
        char = source[index]
        next_char = source[index + 1] if index + 1 < len(source) else ""

        if state == "line_comment":
            if char == "\n":
                state = "code"
            else:
                masked[index] = " "
        elif state == "block_comment":
            if char == "*" and next_char == "/":
                masked[index] = masked[index + 1] = " "
                state = "code"
                index += 1
            elif char != "\n":
                masked[index] = " "
        elif state == "text_block":
            if source.startswith('"""', index):
                masked[index : index + 3] = "   "
                state = "code"
                index += 2
            elif char != "\n":
                masked[index] = " "
        elif state in ("string", "char"):
            if char == "\\":
                masked[index] = " "
                if index + 1 < len(source):
                    if source[index + 1] != "\n":
                        masked[index + 1] = " "
                    index += 1
            elif (state == "string" and char == '"') or (
                state == "char" and char == "'"
            ):
                masked[index] = " "
                state = "code"
            elif char != "\n":
                masked[index] = " "
        elif char == "/" and next_char == "/":
            masked[index] = masked[index + 1] = " "
            state = "line_comment"
            index += 1
        elif char == "/" and next_char == "*":
            masked[index] = masked[index + 1] = " "
            state = "block_comment"
            index += 1
        elif source.startswith('"""', index):
            masked[index : index + 3] = "   "
            state = "text_block"
            index += 2
        elif char == '"':
            masked[index] = " "
            state = "string"
        elif char == "'":
            masked[index] = " "
            state = "char"
        index += 1
    return "".join(masked)


def matching_delimiter(source, start, opening, closing):
    """Return the matching delimiter, ignoring Java comments and literals."""
    code = java_code_only(source)
    depth = 0
    index = start
    while index < len(code):
        if code[index] == opening:
            depth += 1
        elif code[index] == closing:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    raise ValueError(f"unmatched {opening!r} in Java source")


def extract_method(source, name, return_type):
    """Extract a declared Java method body, rejecting ambiguous methods."""
    code = java_code_only(source)
    declaration = re.compile(
        rf"(?m)^[ \t]*(?:(?:public|protected|private)[ \t]+)?"
        rf"(?:static[ \t]+)?(?:@[\w$.]+[ \t]+)?{re.escape(return_type)}[ \t]+"
        rf"{re.escape(name)}[ \t]*\("
    )
    matches = list(declaration.finditer(code))
    if len(matches) != 1:
        raise ValueError(
            f"expected one declaration of {name}(), found {len(matches)}")
    open_paren = code.find("(", matches[0].start(), matches[0].end())
    close_paren = matching_delimiter(code, open_paren, "(", ")")
    body_start = code.find("{", close_paren + 1)
    semicolon = code.find(";", close_paren + 1)
    if body_start == -1 or (semicolon != -1 and semicolon < body_start):
        raise ValueError(f"could not find body for {name}()")
    body_end = matching_delimiter(code, body_start, "{", "}")
    return source[body_start + 1 : body_end]


def extract_extensions_menu_branch(source):
    """Extract the extensions menu branch from onMenuOrKeyboardAction()."""
    method_body = extract_method(source, "onMenuOrKeyboardAction", "boolean")
    code = java_code_only(method_body)
    branch = re.search(
        r"else\s+if\s*\(\s*id\s*==\s*R\.id\.extensions_menu_menu_id\s*\)\s*\{",
        code,
    )
    if branch is None:
        raise ValueError("extensions_menu_menu_id branch not found")
    body_start = code.find("{", branch.start(), branch.end())
    body_end = matching_delimiter(code, body_start, "{", "}")
    return method_body[body_start + 1 : body_end]


def main(argv):
    if len(argv) != 2:
        print(
            f"usage: {Path(argv[0]).name} <chromium-src-root>",
            file=sys.stderr)
        return 2

    root = Path(argv[1]).expanduser()
    paths = {
        "phone_toolbar": root
        / "chrome/browser/ui/android/toolbar/java/res/layout/"
        "toolbar_phone.xml",
        "toolbar_manager": root
        / "chrome/android/java/src/org/chromium/chrome/browser/toolbar/"
        "ToolbarManager.java",
        "app_menu_delegate": root
        / "chrome/android/java/src/org/chromium/chrome/browser/app/appmenu/"
        "AppMenuPropertiesDelegateImpl.java",
        "tabbed_activity": root
        / "chrome/android/java/src/org/chromium/chrome/browser/"
        "ChromeTabbedActivity.java",
        "action_mediator": root
        / "chrome/browser/ui/android/toolbar/java/src/org/chromium/chrome/"
        "browser/toolbar/"
        "extensions/ExtensionActionListMediator.java",
        "crash_log_store": root
        / "chrome/android/java/src/org/chromium/chrome/browser/crash/"
        "CrashLogStore.java",
        "chrome_application_impl": root
        / "chrome/android/java/src/org/chromium/chrome/browser/"
        "ChromeApplicationImpl.java",
        "extensions_toolbar_coordinator_impl": root
        / "chrome/browser/ui/android/toolbar/java/src/org/chromium/chrome/"
        "browser/toolbar/extensions/ExtensionsToolbarCoordinatorImpl.java",
        "java_sources": root / "chrome/android/chrome_java_sources.gni",
        "environment_picker": root
        / "chrome/android/java/src/org/chromium/chrome/browser/environments/"
        "EnvironmentPickerActivity.java",
    }
    missing = [str(path) for path in paths.values() if not path.is_file()]
    if missing:
        for path in missing:
            print(f"ERROR: required file not found: {path}", file=sys.stderr)
        return 2

    contents = {
        name: path.read_text(encoding="utf-8") for name, path in paths.items()
    }
    failures = []

    def require(condition, message):
        if not condition:
            failures.append(message)

    phone_toolbar = re.sub(
        r"<!--.*?-->", "", contents["phone_toolbar"], flags=re.DOTALL
    )
    require(
        "extensions_toolbar_container_stub" in phone_toolbar,
        "toolbar_phone.xml is missing extensions_toolbar_container_stub",
    )
    try:
        ensure_body = extract_method(
            contents["toolbar_manager"],
            "ensureExtensionsToolbarCoordinator",
            "ExtensionsToolbarCoordinator",
        )
        ensure_code = java_code_only(ensure_body)
        require(
            re.search(r"\(\s*ToolbarTablet\s*\)\s*mToolbarLayout", ensure_code)
            is None,
            "ensureExtensionsToolbarCoordinator() still casts "
            "mToolbarLayout",
        )
        # Not just "no cast": an empty `return null` ensure must fail too.
        # The cleanup lambda calls setExtensionsToolbarCoordinator(null), so
        # the setter check requires the field as its argument.
        for pattern, message in (
            (r"\bfindViewById\s*\(\s*R\.id\.extensions_toolbar_container_stub\s*\)",
             "ensureExtensionsToolbarCoordinator() does not find the "
             "extensions toolbar stub"),
            (r"ExtensionsToolbarCoordinator\s*\.\s*maybeCreate\s*\(",
             "ensureExtensionsToolbarCoordinator() does not call "
             "ExtensionsToolbarCoordinator.maybeCreate()"),
            (r"\bsetExtensionsToolbarCoordinator\s*\(\s*"
             r"mExtensionsToolbarCoordinator\s*\)",
             "ensureExtensionsToolbarCoordinator() does not set the "
             "created coordinator on the toolbar"),
            (r"\breturn\s+mExtensionsToolbarCoordinator\s*;",
             "ensureExtensionsToolbarCoordinator() does not return the "
             "coordinator field"),
        ):
            require(re.search(pattern, ensure_code) is not None, message)
    except ValueError as error:
        failures.append(
            f"cannot inspect ensureExtensionsToolbarCoordinator(): {error}")

    # Width cap: toolbar_button_width and fitActionsWithinWidth both occur
    # elsewhere in this file upstream, so require them together inside one
    # `if (mWasWindowCompact)` block (other mWasWindowCompact uses are fine).
    coordinator_code = java_code_only(
        contents["extensions_toolbar_coordinator_impl"])
    compact_cap = False
    for guard in re.finditer(
            r"\bif\s*\(\s*mWasWindowCompact\s*\)\s*\{", coordinator_code):
        block_start = coordinator_code.find("{", guard.start(), guard.end())
        try:
            block_end = matching_delimiter(
                coordinator_code, block_start, "{", "}")
        except ValueError:
            continue
        block = coordinator_code[block_start + 1 : block_end]
        if (re.search(r"R\.dimen\.toolbar_button_width", block)
                and re.search(
                    r"\bfitActionsWithinWidth\s*\(\s*2\s*\*\s*[A-Za-z_]\w*",
                    block)):
            compact_cap = True
    require(
        compact_cap,
        "ExtensionsToolbarCoordinatorImpl is missing the compact-window "
        "width cap (fitActionsWithinWidth(2 * toolbar button width) under "
        "mWasWindowCompact)",
    )

    try:
        app_menu_body = extract_method(
            contents["app_menu_delegate"],
            "shouldShowExtensionsItem",
            "boolean",
        )
        require(
            "IS_DESKTOP_ANDROID" not in java_code_only(app_menu_body),
            "shouldShowExtensionsItem() still checks IS_DESKTOP_ANDROID",
        )
    except ValueError as error:
        failures.append(f"cannot inspect shouldShowExtensionsItem(): {error}")

    try:
        menu_branch = extract_extensions_menu_branch(
            contents["tabbed_activity"])
        require(
            re.search(
                r"\bassumeNonNull\s*\(\s*coordinator\s*\)",
                java_code_only(menu_branch),
            )
            is None,
            "extensions_menu_menu_id branch still assumeNonNull(coordinator)",
        )
        require(
            "ensureExtensionsToolbarCoordinator"
            in java_code_only(menu_branch),
            "extensions_menu_menu_id branch does not call "
            "ensureExtensionsToolbarCoordinator()",
        )
    except ValueError as error:
        failures.append(f"cannot inspect extensions menu branch: {error}")

    for method in ("requestActionVisibility", "undoPopout"):
        try:
            body = extract_method(contents["action_mediator"], method, "void")
            require(
                re.search(
                    r"\breconcileActionItems\s*\(", java_code_only(body)
                )
                is not None,
                f"{method}() does not call reconcileActionItems()",
            )
        except ValueError as error:
            failures.append(f"cannot inspect {method}(): {error}")

    require(
        re.search(
            r'(?m)^[ \t]*"java/src/org/chromium/chrome/browser/crash/'
            r'CrashLogStore\.java"[ \t]*,?[ \t]*$',
            re.sub(r"(?m)//.*$", "", contents["java_sources"]),
        )
        is not None,
        "CrashLogStore.java is not registered in chrome_java_sources.gni",
    )
    try:
        extract_method(contents["environment_picker"], "showCrashLog", "void")
        show_crash_log_pattern = (
            r"setOnClickListener\s*\(\s*view\s*->\s*showCrashLog"
            r"\s*\(\s*\)\s*\)"
        )
        show_crash_log_click_listener = re.search(
            show_crash_log_pattern,
            java_code_only(contents["environment_picker"]),
        )
        require(
            show_crash_log_click_listener is not None,
            "EnvironmentPickerActivity does not call showCrashLog() from UI",
        )
    except ValueError as error:
        failures.append(f"cannot inspect showCrashLog(): {error}")

    # Crash log half: existence + gni + button are not enough -- the install
    # call site, the handler chain, and the file write must all be present.
    try:
        on_create_code = java_code_only(extract_method(
            contents["chrome_application_impl"], "onCreate", "void"))
        require(
            re.search(r"CrashLogStore\s*\.\s*install\s*\(", on_create_code)
            is not None,
            "ChromeApplicationImpl.onCreate() does not call "
            "CrashLogStore.install()",
        )
    except ValueError as error:
        failures.append(
            f"cannot inspect ChromeApplicationImpl.onCreate(): {error}")

    try:
        install_code = java_code_only(extract_method(
            contents["crash_log_store"], "install", "void"))
        for pattern, message in (
            (r"\bgetDefaultUncaughtExceptionHandler\s*\(",
             "CrashLogStore.install() does not capture the previous "
             "exception handler"),
            (r"\bsetDefaultUncaughtExceptionHandler\s*\(",
             "CrashLogStore.install() does not wrap the default "
             "exception handler"),
            (r"\bwriteCrash\s*\(",
             "CrashLogStore.install() does not write the uncaught crash"),
        ):
            require(re.search(pattern, install_code) is not None, message)
        finally_calls_parent = False
        finally_match = re.search(r"\bfinally\s*\{", install_code)
        if finally_match is not None:
            finally_start = install_code.find(
                "{", finally_match.start(), finally_match.end())
            finally_end = matching_delimiter(
                install_code, finally_start, "{", "}")
            finally_calls_parent = re.search(
                r"\bparent\s*\.\s*uncaughtException\s*\(",
                install_code[finally_start + 1 : finally_end],
            ) is not None
        require(
            finally_calls_parent,
            "CrashLogStore.install() does not call "
            "parent.uncaughtException() from finally",
        )
    except ValueError as error:
        failures.append(f"cannot inspect CrashLogStore.install(): {error}")

    try:
        write_crash_code = java_code_only(extract_method(
            contents["crash_log_store"], "writeCrash", "void"))
        for pattern, message in (
            (r"\.\s*printStackTrace\s*\(",
             "CrashLogStore.writeCrash() does not capture the stack trace"),
            (r"\bgetFilesDir\s*\(\s*\)\s*,\s*CRASH_FILE\b",
             "CrashLogStore.writeCrash() does not target CRASH_FILE in "
             "getFilesDir()"),
            (r"\bFileOutputStream\b",
             "CrashLogStore.writeCrash() does not open a file stream"),
            (r"\.\s*write\s*\(",
             "CrashLogStore.writeCrash() does not write the crash"),
        ):
            require(re.search(pattern, write_crash_code) is not None, message)
    except ValueError as error:
        failures.append(f"cannot inspect CrashLogStore.writeCrash(): {error}")

    if failures:
        print("EXTENSIONS-PHONE: FAIL")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("EXTENSIONS-PHONE: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
