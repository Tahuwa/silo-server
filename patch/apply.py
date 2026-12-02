#!/usr/bin/env python3
"""Apply the artwork-quality patch to a Silo Server source tree.

Usage: python3 patch/apply.py <path-to-silo-server-checkout>

Every edit matches the upstream code by structure, not by exact value, and
must land exactly once. If upstream renames or moves anything, this exits
non-zero instead of producing an image that is silently unpatched.

What changes (see README.md for the reasoning):
  - WebP quality 90 -> 95 for every cached artwork variant
  - cached "original" longest edge at least 3000 px (upstream: 3840 since v3)
  - poster/still ladders gain 1280 px ("large": tvOS, Infuse) and 780 px (the
    served size below; upstream dropped it in ladder v3) rungs
  - LadderVersion + 100 so Silo backfills the new rungs for existing artwork
  - poster/still sizes served to apps, in every path Silo picks them:
      * explicit image_size=small / medium     300 / 500 -> 780
      * no image_size (web UI, most endpoints) 500       -> 780
      * hard-coded card / featured paths       300 / 500 -> 780
    and backdrop cards (small / hard-coded card path) 300 -> 1280.
    Artwork cached before ladder v3 already has w780 posters / stills and
    w1280 backdrops, so none of this waits on the ladder backfill.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

WEBP_QUALITY = 95
MAX_ORIGINAL_DIMENSION = 3000
POSTER_TOP_RUNG = 1280
POSTER_SERVED_WIDTH = 780      # small, medium and size-less poster/still requests
BACKDROP_CARD_WIDTH = 1280     # small backdrop requests (landscape cards)
LADDER_VERSION_OFFSET = 100

MARK = "silo-server-hq"


class PatchError(Exception):
    pass


def sub_once(path: Path, pattern: str, repl, what: str, flags: int = 0) -> None:
    text = path.read_text(encoding="utf-8")
    new, count = re.subn(pattern, repl, text, flags=flags)
    if count != 1:
        raise PatchError(f"{what}: expected exactly 1 match in {path}, found {count}")
    path.write_text(new, encoding="utf-8")
    print(f"  ok  {what}")


def find_defining_file(pkg: Path, pattern: str, what: str) -> Path:
    """The one non-test .go file in pkg whose text matches pattern.

    Upstream moves constants between files of a package (MaxCachedOriginalDimension
    went from imageutil.go to shared.go), so look across the package instead of
    pinning a file name.
    """
    hits = [
        f for f in sorted(pkg.glob("*.go"))
        if not f.name.endswith("_test.go") and re.search(pattern, f.read_text(encoding="utf-8"))
    ]
    if len(hits) != 1:
        names = ", ".join(f.name for f in hits) or "none"
        raise PatchError(f"{what}: expected exactly 1 defining file in {pkg}, found {names}")
    return hits[0]


def add_file(root: Path, rel: str, content: str) -> None:
    path = root / rel
    if path.exists():
        raise PatchError(f"{rel} already exists — upstream added a file with our name?")
    path.write_text(content, encoding="utf-8")
    print(f"  ok  added {rel}")


def patch(root: Path) -> None:
    imageutil_pkg = root / "internal/imageutil"
    artworkkey = root / "internal/artworkkey/artworkkey.go"
    imagesize = root / "internal/imagesize/imagesize.go"
    catalog = root / "internal/catalog/detail.go"
    handlers = root / "internal/api/handlers/items.go"
    if not imageutil_pkg.is_dir():
        raise PatchError("missing internal/imageutil — upstream layout changed")
    webp_re = r"(\bwebpQuality\s*=\s*)(\d+)"
    original_re = r"(\bconst MaxCachedOriginalDimension\s*=\s*)(\d+)"
    webp_file = find_defining_file(imageutil_pkg, webp_re, "WebP quality")
    original_file = find_defining_file(imageutil_pkg, original_re, "original cap")
    for f in (webp_file, original_file, artworkkey, imagesize, catalog, handlers):
        if not f.is_file():
            raise PatchError(f"missing {f.relative_to(root)} — upstream layout changed")
        if MARK in f.read_text(encoding="utf-8"):
            raise PatchError(f"{f.relative_to(root)} is already patched")

    # ── Encoding ─────────────────────────────────────────────────────────────
    # Floors, not fixed values: upstream raising one past ours must not be
    # undone (ladder v3 raised the original cap to 3840).
    def at_least(floor: int, what: str):
        def repl(m: re.Match) -> str:
            upstream = int(m.group(2))
            if upstream >= floor:
                print(f"  --  {what}: upstream already {upstream}, kept")
                return m.group(0)
            return f"{m.group(1)}{floor} // {MARK}: upstream {upstream}"
        return repl

    sub_once(
        webp_file,
        webp_re,
        at_least(WEBP_QUALITY, "WebP quality"),
        f"WebP quality >= {WEBP_QUALITY}",
    )
    sub_once(
        original_file,
        original_re,
        at_least(MAX_ORIGINAL_DIMENSION, "original cap"),
        f"original cap >= {MAX_ORIGINAL_DIMENSION}px",
    )

    # ── Ladder ───────────────────────────────────────────────────────────────
    # Rungs are only ever added, never removed: upstream's backfill and its
    # database fence check for upstream's own rungs (poster w1000, still
    # w1280), so the patched ladder must stay a superset of upstream's.
    def ladder_re(label: str) -> str:
        # The case label, any comment lines under it, then the return literal.
        return rf"({label}[^\n]*\n(?:\s*//[^\n]*\n)*\s*return \[\]int\{{)([^}}]*)\}}"

    def add_rungs(m: re.Match) -> str:
        widths = [int(w) for w in re.findall(r"\d+", m.group(2))]
        if not widths:
            raise PatchError("ladder is empty")
        # Every size we serve must name a rung that exists, or posters 404.
        widths = sorted(set(widths) | {POSTER_TOP_RUNG, POSTER_SERVED_WIDTH}, reverse=True)
        return f"{m.group(1)}{', '.join(map(str, widths))}}} // {MARK}"

    rungs = f"{POSTER_TOP_RUNG}, {POSTER_SERVED_WIDTH}"
    sub_once(artworkkey, ladder_re(r"default:\s*//\s*poster\b"), add_rungs,
             f"poster ladder += {rungs}")
    text = artworkkey.read_text(encoding="utf-8")
    if re.search(r"\bcase ImageStill:", text):
        sub_once(artworkkey, ladder_re(r"\bcase ImageStill:"), add_rungs,
                 f"still ladder += {rungs}")
    elif not re.search(r"default:\s*//[^\n]*\bstill\b", text):
        raise PatchError("still ladder not found: no case ImageStill, and the poster default no longer covers still")
    sub_once(
        artworkkey,
        r"(\bconst LadderVersion\s*=\s*)(\d+)",
        lambda m: f"{m.group(1)}{int(m.group(2)) + LADDER_VERSION_OFFSET} // {MARK}: upstream + {LADDER_VERSION_OFFSET}",
        f"LadderVersion + {LADDER_VERSION_OFFSET}",
    )
    # The backdrop card size must exist in the backdrop ladder.
    backdrop = re.search(ladder_re(r"\bcase ImageBackdrop:"), artworkkey.read_text(encoding="utf-8"))
    if not backdrop or str(BACKDROP_CARD_WIDTH) not in re.findall(r"\d+", backdrop.group(2)):
        raise PatchError(f"backdrop ladder has no {BACKDROP_CARD_WIDTH} rung")

    # ── Served sizes: explicit image_size (apps, Jellyfin-mode cards) ────────
    # Only posters/stills/backdrops: logo/profile/banner ladders differ.
    sub_once(
        imagesize,
        r"(func Variant\(imageType string, size Size\) string \{\n)",
        (
            r"\g<1>"
            f"\tif v, ok := hqVariant(imageType, size); ok {{ // {MARK}\n"
            "\t\treturn v\n"
            "\t}\n"
        ),
        f"explicit small/medium -> w{POSTER_SERVED_WIDTH} (posters/stills)",
    )
    add_file(root, "internal/imagesize/hq_patch.go", f"""package imagesize

// {MARK}: sharper artwork for card- and default-size requests.

import (
\t"strings"

\t"github.com/Silo-Server/silo-server/internal/artworkkey"
)

// hqVariant overrides the rung an explicit size resolves to. Posters and
// stills get the {POSTER_SERVED_WIDTH} px rung for small and medium; backdrop cards (small)
// get {BACKDROP_CARD_WIDTH} px. Large and original keep the ladder's answer.
func hqVariant(imageType string, size Size) (string, bool) {{
\tswitch strings.ToLower(strings.TrimSpace(imageType)) {{
\tcase artworkkey.ImagePoster, artworkkey.ImageStill:
\t\tif size == Small || size == Medium || size == Unset {{
\t\t\treturn widthVariant({POSTER_SERVED_WIDTH}), true
\t\t}}
\tcase artworkkey.ImageBackdrop:
\t\tif size == Small {{
\t\t\treturn widthVariant({BACKDROP_CARD_WIDTH}), true
\t\t}}
\t}}
\treturn "", false
}}
""")

    # ── Served sizes: no image_size (web UI and most endpoints) ──────────────
    sub_once(
        catalog,
        r"(func cachedImageVariantKey\(imageType, size string\) string \{\n)",
        (
            r"\g<1>"
            f"\tif v, ok := hqLegacyVariant(imageType, size); ok {{ // {MARK}\n"
            "\t\treturn v\n"
            "\t}\n"
        ),
        f"size-less poster/still -> w{POSTER_SERVED_WIDTH}",
    )
    add_file(root, "internal/catalog/hq_patch.go", f"""package catalog

// {MARK}: sharper artwork for requests that name no image_size.

import "strings"

// hqLegacyVariant overrides cachedImageVariantKey's historical defaults for
// size-less requests: posters and stills get the {POSTER_SERVED_WIDTH} px rung instead of
// 500. Explicit sizes and widths ("width:N") are left to imagesize.Variant.
func hqLegacyVariant(imageType, size string) (string, bool) {{
\tif strings.TrimSpace(size) != "" {{
\t\treturn "", false
\t}}
\tswitch imageType {{
\tcase "poster", "still":
\t\treturn "w{POSTER_SERVED_WIDTH}", true
\t}}
\treturn "", false
}}
""")

    # ── Served sizes: hard-coded card / featured paths ───────────────────────
    sub_once(
        handlers,
        r'return strings\.Replace\(path, "/original\.", "/w300\.", 1\)',
        f'return strings.Replace(path, "/original.", "/"+hqCardVariant(path)+".", 1) // {MARK}',
        f"card thumbnails -> w{POSTER_SERVED_WIDTH} (posters/stills), w{BACKDROP_CARD_WIDTH} (backdrops)",
    )
    sub_once(
        handlers,
        r'return strings\.Replace\(path, "/original\.", "/w500\.", 1\)',
        f'return strings.Replace(path, "/original.", "/"+hqFeaturedVariant(path)+".", 1) // {MARK}',
        f"featured posters -> w{POSTER_SERVED_WIDTH}",
    )
    add_file(root, "internal/api/handlers/hq_patch.go", f"""package handlers

// {MARK}: sharper artwork on the card and featured paths.

import "github.com/Silo-Server/silo-server/internal/catalog"

// hqCardVariant replaces cardThumbnailPath's fixed w300. Other image types
// keep w300 — their ladders may not carry the wider rungs.
func hqCardVariant(path string) string {{
\tswitch catalog.ImageTypeFromCachedPath(path) {{
\tcase "poster", "still":
\t\treturn "w{POSTER_SERVED_WIDTH}"
\tcase "backdrop":
\t\treturn "w{BACKDROP_CARD_WIDTH}"
\t}}
\treturn "w300"
}}

// hqFeaturedVariant replaces featuredPosterPath's fixed w500.
func hqFeaturedVariant(path string) string {{
\tswitch catalog.ImageTypeFromCachedPath(path) {{
\tcase "poster", "still":
\t\treturn "w{POSTER_SERVED_WIDTH}"
\t}}
\treturn "w500"
}}
""")

    # ── Tests the workflow runs before building ──────────────────────────────
    add_file(root, "internal/imagesize/hq_patch_test.go", f"""package imagesize

// {MARK}: pins the artwork-quality patch.

import (
\t"slices"
\t"testing"

\t"github.com/Silo-Server/silo-server/internal/artworkkey"
)

func TestHQPatch(t *testing.T) {{
\tcases := []struct {{
\t\timageType string
\t\tsize      Size
\t\twant      string
\t}}{{
\t\t{{"poster", Small, "w{POSTER_SERVED_WIDTH}"}},
\t\t{{"poster", Medium, "w{POSTER_SERVED_WIDTH}"}},
\t\t{{"poster", Large, "w{POSTER_TOP_RUNG}"}},
\t\t{{"poster", Original, "original"}},
\t\t{{"still", Small, "w{POSTER_SERVED_WIDTH}"}},
\t\t{{"still", Medium, "w{POSTER_SERVED_WIDTH}"}},
\t\t{{"still", Large, "w{POSTER_TOP_RUNG}"}},
\t\t{{"backdrop", Small, "w{BACKDROP_CARD_WIDTH}"}},
\t\t{{"backdrop", Medium, "w1920"}},
\t\t// Types the patch leaves alone.
\t\t{{"logo", Small, "w500"}},
\t\t{{"logo", Medium, "w500"}},
\t\t{{"profile", Small, "w300"}},
\t\t{{"profile", Medium, "w500"}},
\t\t// Explicit widths still pick the narrowest rung that covers them.
\t\t{{"poster", Width(600), "w{POSTER_SERVED_WIDTH}"}},
\t\t{{"poster", Width(1100), "w{POSTER_TOP_RUNG}"}},
\t}}
\tfor _, c := range cases {{
\t\tif got := Variant(c.imageType, c.size); got != c.want {{
\t\t\tt.Errorf("Variant(%q, %q) = %q, want %q", c.imageType, c.size, got, c.want)
\t\t}}
\t}}
\t// Every size must resolve to a rung that actually gets generated.
\tfor _, typ := range []string{{"poster", "still", "logo", "profile", "backdrop", "thumb", "banner", "disc"}} {{
\t\tfor _, size := range All {{
\t\t\tif v := Variant(typ, size); !slices.Contains(artworkkey.VariantNames(typ), v) {{
\t\t\t\tt.Errorf("Variant(%q, %q) = %q is not generated (ladder %v)", typ, size, v, artworkkey.VariantNames(typ))
\t\t\t}}
\t\t}}
\t}}
}}
""")
    add_file(root, "internal/catalog/hq_patch_test.go", f"""package catalog

// {MARK}: pins the size-less defaults.

import "testing"

func TestHQPatchLegacyDefaults(t *testing.T) {{
\tcases := []struct{{ imageType, size, want string }}{{
\t\t{{"poster", "", "w{POSTER_SERVED_WIDTH}"}},
\t\t{{"still", "", "w{POSTER_SERVED_WIDTH}"}},
\t\t{{"poster", "small", "w{POSTER_SERVED_WIDTH}"}},
\t\t{{"poster", "large", "w{POSTER_TOP_RUNG}"}},
\t\t{{"poster", "original", "original"}},
\t\t{{"backdrop", "", "w1920"}},
\t\t{{"backdrop", "small", "w{BACKDROP_CARD_WIDTH}"}},
\t\t{{"logo", "", "w500"}},
\t\t{{"poster", "width:1100", "w{POSTER_TOP_RUNG}"}},
\t}}
\tfor _, c := range cases {{
\t\tif got := cachedImageVariantKey(c.imageType, c.size); got != c.want {{
\t\t\tt.Errorf("cachedImageVariantKey(%q, %q) = %q, want %q", c.imageType, c.size, got, c.want)
\t\t}}
\t}}
}}
""")
    add_file(root, "internal/api/handlers/hq_patch_test.go", f"""package handlers

// {MARK}: pins the card / featured paths.

import "testing"

func TestHQPatchCardPaths(t *testing.T) {{
\tcases := []struct{{ in, card, featured string }}{{
\t\t{{"tmdb/movies/550/poster/original.abc.webp", "tmdb/movies/550/poster/w{POSTER_SERVED_WIDTH}.abc.webp", "tmdb/movies/550/poster/w{POSTER_SERVED_WIDTH}.abc.webp"}},
\t\t{{"tmdb/tv/1/season/1/episode/2/still/original.abc.webp", "tmdb/tv/1/season/1/episode/2/still/w{POSTER_SERVED_WIDTH}.abc.webp", "tmdb/tv/1/season/1/episode/2/still/w{POSTER_SERVED_WIDTH}.abc.webp"}},
\t\t{{"tmdb/movies/550/backdrop/original.abc.webp", "tmdb/movies/550/backdrop/w{BACKDROP_CARD_WIDTH}.abc.webp", "tmdb/movies/550/backdrop/w500.abc.webp"}},
\t\t{{"tmdb/people/9/profile/original.abc.webp", "tmdb/people/9/profile/w300.abc.webp", "tmdb/people/9/profile/w500.abc.webp"}},
\t\t{{"https://image.tmdb.org/t/p/original/x.jpg", "https://image.tmdb.org/t/p/original/x.jpg", "https://image.tmdb.org/t/p/original/x.jpg"}},
\t}}
\tfor _, c := range cases {{
\t\tif got := cardThumbnailPath(c.in); got != c.card {{
\t\t\tt.Errorf("cardThumbnailPath(%q) = %q, want %q", c.in, got, c.card)
\t\t}}
\t\tif got := featuredPosterPath(c.in); got != c.featured {{
\t\t\tt.Errorf("featuredPosterPath(%q) = %q, want %q", c.in, got, c.featured)
\t\t}}
\t}}
}}
""")


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    root = Path(sys.argv[1]).resolve()
    print(f"Patching {root}")
    try:
        patch(root)
    except PatchError as exc:
        print(f"PATCH FAILED: {exc}", file=sys.stderr)
        return 1
    print("Patch applied.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
