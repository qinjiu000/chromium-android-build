#!/usr/bin/env bash
# =============================================================================
# Android build (adapted from iNWEB-Browser scripts/build_android.sh)
#
# Runs on the GitHub-hosted runner, inside the build-hop workflow's time box.
# Generates the build directory with the committed GN arguments, applies the
# android_stealth.patch, and builds the upstream chrome_public_apk target
# with PLAIN NINJA.
#
# Plain ninja is not a preference — it is the load-bearing choice of the
# whole chain. autoninja dispatches to siso, whose incremental state
# (action/deps records) does NOT survive the cross-runner out/ transfer:
# iNWEB hops 4-7 each re-executed ~30k edges per box (~14 h wasted) before
# the chain switched to plain ninja at hop 9. Plain ninja rests on
# mtime/size restat, which the transferred state satisfies (tree mtimes
# normalized to a fixed epoch; out/ artifact mtimes preserved by tar).
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# Build variant, from the workflow (CAB_BUILD_TYPE env). development is the
# default so a bare local run behaves exactly as before this variable
# existed. release uses args-release.gn and out/release; official uses
# args-official.gn and out/official.
CAB_BUILD_TYPE="${CAB_BUILD_TYPE:-development}"
case "$CAB_BUILD_TYPE" in
  development|release|official) ;;
  *)
    echo "ERROR: unknown CAB_BUILD_TYPE '$CAB_BUILD_TYPE' (want development, release or official)" >&2
    exit 2
    ;;
esac

ARGS_FILE="$ROOT/config/chromium/args-${CAB_BUILD_TYPE}.gn"
if [ ! -f "$ARGS_FILE" ]; then
  echo "ERROR: missing GN args file: $ARGS_FILE" >&2
  exit 2
fi

PATCH_FILE="$ROOT/android_stealth.patch"
if [ ! -s "$PATCH_FILE" ]; then
  echo "ERROR: missing patch file: $PATCH_FILE" >&2
  exit 2
fi

WORKSPACE="${CAB_WORKSPACE:-$ROOT/chromium}"
if [ ! -d "$WORKSPACE/src" ]; then
  echo "ERROR: Chromium source not found at $WORKSPACE/src" >&2
  echo "       run scripts/fetch_chromium.sh first" >&2
  exit 2
fi

export PATH="$WORKSPACE/depot_tools:$PATH"
cd "$WORKSPACE/src"

# Apply the stealth patch. Every step is checked explicitly: a hop that
# cannot build must fail loudly instead of packaging state as if nothing
# had happened (iNWEB hop 31 reported "success" while gn gen had failed).
git apply --check "$PATCH_FILE" ||
  { echo "FATAL: android_stealth.patch does not apply cleanly to this tree" >&2; exit 3; }
git apply "$PATCH_FILE" ||
  { echo "FATAL: patch application failed" >&2; exit 3; }
git diff --check ||
  { echo "FATAL: patch left whitespace errors" >&2; exit 3; }
echo "Patch applied:"
git diff --stat | tail -3

# Apply the fingerprint-browser patch set (phase 2; see patches/fingerprint/series).
# Applied AFTER the stealth patch — it builds on the --stealth-seed mechanism
# (per-environment seed injection from the Java launcher). Applied BEFORE the
# de-Google set; the two sets touch disjoint files, so order between them is
# not load-bearing, but keep it stable for reproducibility.
FINGERPRINT_DIR="$ROOT/patches/fingerprint"
if [ ! -f "$FINGERPRINT_DIR/series" ]; then
  echo "ERROR: missing fingerprint patch series: $FINGERPRINT_DIR/series" >&2
  exit 2
fi
while IFS= read -r patch; do
  [ -n "$patch" ] || continue
  git apply --check "$FINGERPRINT_DIR/$patch" ||
    { echo "FATAL: fingerprint patch $patch does not apply cleanly to this tree" >&2; exit 3; }
  git apply "$FINGERPRINT_DIR/$patch" ||
    { echo "FATAL: failed to apply fingerprint patch $patch" >&2; exit 3; }
done < "$FINGERPRINT_DIR/series"
git diff --check ||
  { echo "FATAL: fingerprint patches left whitespace errors" >&2; exit 3; }
echo "Fingerprint patches applied: $(grep -c . "$FINGERPRINT_DIR/series") patches"

# Apply the CPython patch set (phase 3; see patches/cpython/series).
# Applied AFTER the fingerprint set; the two sets touch disjoint files.
CPYTHON_DIR="$ROOT/patches/cpython"
if [ ! -f "$CPYTHON_DIR/series" ]; then
  echo "ERROR: missing CPython patch series: $CPYTHON_DIR/series" >&2
  exit 2
fi
while IFS= read -r patch; do
  [ -n "$patch" ] || continue
  git apply --check "$CPYTHON_DIR/$patch" ||
    { echo "FATAL: CPython patch $patch does not apply cleanly to this tree" >&2; exit 3; }
  git apply "$CPYTHON_DIR/$patch" ||
    { echo "FATAL: failed to apply CPython patch $patch" >&2; exit 3; }
done < "$CPYTHON_DIR/series"
git diff --check ||
  { echo "FATAL: CPython patches left whitespace errors" >&2; exit 3; }
echo "CPython patches applied: $(grep -c . "$CPYTHON_DIR/series") patches"

# Apply the selective de-Google patch set (ungoogled-chromium 158 patches,
# adapted for 159; see patches/ungoogled/series). Applied AFTER the stealth
# patch — the set was verified against the stealth-patched tree. Each patch
# is checked before applying; a failure aborts the hop.
UNGOOGLED_DIR="$ROOT/patches/ungoogled"
if [ ! -f "$UNGOOGLED_DIR/series" ]; then
  echo "ERROR: missing de-Google patch series: $UNGOOGLED_DIR/series" >&2
  exit 2
fi
while IFS= read -r patch; do
  [ -n "$patch" ] || continue
  git apply --check "$UNGOOGLED_DIR/$patch" ||
    { echo "FATAL: de-Google patch $patch does not apply cleanly to this tree" >&2; exit 3; }
  git apply "$UNGOOGLED_DIR/$patch" ||
    { echo "FATAL: failed to apply de-Google patch $patch" >&2; exit 3; }
done < "$UNGOOGLED_DIR/series"
git diff --check ||
  { echo "FATAL: de-Google patches left whitespace errors" >&2; exit 3; }
echo "De-Google patches applied: $(grep -c . "$UNGOOGLED_DIR/series") patches"

# Domain substitution — AFTER all patches (patch context lines may contain
# Google domains that substitution would rewrite, breaking the patch).
# Rewrites hardcoded Google service domains to dead domains, except the
# kept services (Google Search, Web Store, Safe Browsing endpoints).
python3 "$ROOT/scripts/domain_substitution.py" "$WORKSPACE/src" ||
  { echo "FATAL: domain substitution failed" >&2; exit 3; }

# The Web Store is a kept service, but hop6 proved substitution can kill it
# silently (new store hosts rewritten to dead domains, every gate green,
# grey "Add to Chrome" on the phone). Verify runs this check in simulation;
# here it runs against the tree the real substitution just rewrote, and a
# failure aborts the hop before hours of compilation build on a dead store.
python3 "$ROOT/scripts/check_webstore_domains.py" "$WORKSPACE/src" --already-substituted ||
  { echo "FATAL: Web Store domains did not survive domain substitution" >&2; exit 3; }

# Fetch the CPython prebuilt (phase 3) into the tree — BEFORE gn gen, and
# BEFORE the mtime normalization below so the fetched files also get the
# fixed epoch. Idempotent: later hops reuse the transferred prebuilt dir.
bash "$ROOT/scripts/fetch_python.sh" "$WORKSPACE/src" arm64-v8a ||
  { echo "FATAL: CPython fetch failed" >&2; exit 3; }

OUT_DIR="out/${CAB_BUILD_TYPE}"

# mtime discipline, part 2 — the part that actually works (iNWEB hops 29/30).
#
# The hop workflow normalizes the tree to a fixed epoch BEFORE this script
# runs, then this script applies the patch, which rewrites every patched
# file with a CURRENT mtime. Those files are then newer than the resumed
# out/ artifacts, so ninja treats every patched input as changed and
# re-executes the graph instead of resuming. Measured at iNWEB: hop 29
# advanced 220 edges and hop 30 only 49, both re-running the C++ edges of
# the patched targets — the resumed state was buying almost nothing.
#
# Normalizing again here, with the patch already in place, is what makes
# the inputs permanently "not newer" than the artifacts. Keep it after the
# patch application above; moving it earlier silently disables it.
find "$WORKSPACE/src" -path "$WORKSPACE/src/$OUT_DIR" -prune -o \
  -exec touch -h -c -d '2020-01-01 00:00:00 UTC' {} +
gn gen "$OUT_DIR" --args="$(cat "$ARGS_FILE")" ||
  { echo "FATAL: gn gen failed (see the error above)" >&2; exit 4; }

# Record build metadata for reproducibility (stamp consumed by CI).
{
  echo "chromium_tag=${CHROMIUM_TAG:-$(sed -n 's/^CHROMIUM_TAG=//p' "$ROOT/config/chromium/BASELINE" | tr -d '[:space:]')}"
  echo "chromium_head=$(git rev-parse HEAD)"
  echo "channel=${CAB_BUILD_TYPE}"
  echo "gn_args_file=$ARGS_FILE"
  echo "built_at_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
} > "$OUT_DIR/cab_build_metadata.txt"

# Chromium's android_static_analysis steps (Java validate_deps etc.)
# hard-require AUTONINJA_BUILD_ID even under plain ninja — without it they
# raise "AUTONINJA_BUILD_ID is not set ... requires autoninja integration"
# (hit at iNWEB hop 13, edge ~10390). This repo sets
# android_static_analysis="off" in both args files, which removes those
# steps; the ID is still exported as belt-and-braces. With the ID set but
# no AUTONINJA_STDOUT_NAME, server_utils.MaybeRunCommand deliberately falls
# back to normal LOCAL execution.
export AUTONINJA_BUILD_ID="${AUTONINJA_BUILD_ID:-cab-$$-$(date +%s)}"

CAB_BUILD_DRYRUN="${CAB_BUILD_DRYRUN:-false}"
if [ "$CAB_BUILD_DRYRUN" = "true" ] || [ "$CAB_BUILD_DRYRUN" = "1" ]; then
  ninja -C "$OUT_DIR" -n chrome_public_apk > "$OUT_DIR/ninja_dryrun.txt"
  echo "ninja dry-run: $(wc -l < "$OUT_DIR/ninja_dryrun.txt") commands would run"
  echo "--- first 20 planned commands ---"
  head -20 "$OUT_DIR/ninja_dryrun.txt"
  echo "--- why dirty (explain, first 40) ---"
  ninja -C "$OUT_DIR" -n -d explain chrome_public_apk 2>&1 | head -40
else
  ninja -C "$OUT_DIR" -j "${NINJA_JOBS:-6}" chrome_public_apk
fi

echo "Build complete."
echo "  output dir : $OUT_DIR"
echo "  metadata   : $OUT_DIR/cab_build_metadata.txt"
ls -lh "$OUT_DIR/apks/" || true
