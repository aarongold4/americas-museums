#!/usr/bin/env python3
"""
Replace hero_image URLs that are museum logos with actual building photographs.

For each museum whose current hero_image URL looks like a logo/wordmark/SVG,
this queries Wikipedia for the article's image list, filters to real
photographs (JPEGs, not logos/seals/flags/plans, landscape-leaning),
and writes the winner back to the museum JSON.

Idempotent: safe to re-run; skips museums whose hero_image is already a real photo.
Meant to run from GitHub Actions (no proxy rate limits there) via workflow_dispatch.
"""
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MUSEUMS = ROOT / "src" / "content" / "museums"
UA = "AmericasMuseumsBot/1.0 (admin@americasmuseums.com)"

# Known Wikipedia article titles for museums whose article title differs from
# their display name. Falls back to a derived title otherwise.
WIKI_TITLE = {
    "de-young-museum": "De_Young_Museum",
    "united-states-holocaust-memorial-museum": "United_States_Holocaust_Memorial_Museum",
    "national-portrait-gallery": "National_Portrait_Gallery_(United_States)",
    "art-institute-of-chicago": "Art_Institute_of_Chicago",
    "field-museum": "Field_Museum_of_Natural_History",
    "la-brea-tar-pits-and-museum": "La_Brea_Tar_Pits",
    "national-museum-of-african-american-music": "National_Museum_of_African_American_Music",
    "museum-of-flight": "Museum_of_Flight",
    "museum-of-pop-culture": "Museum_of_Pop_Culture",
    "glbt-historical-society-museum": "GLBT_Historical_Society",
    "oregon-historical-society-museum": "Oregon_Historical_Society",
    "legion-of-honor": "Legion_of_Honor_(museum)",
}

# Hand-picked overrides. Written as (filename, credit).
OVERRIDES = {
    "national-portrait-gallery": (
        "Frederick Douglass (circa 1879) (cropped).jpg",
        "Frederick Douglass, ca. 1879, by George Kendall Warren · Public domain · via Wikimedia Commons",
    ),
    # USHMM: never ship the Auschwitz replica gate as the thumbnail hero —
    # it reads poorly without context. Use the 14th Street facade instead.
    "united-states-holocaust-memorial-museum": (
        "USHMM 2007.jpg",
        "via Wikimedia Commons",
    ),
}

LOGO_RE = re.compile(r"logo|wordmark|svg$", re.I)
JUNK_RE = re.compile(
    r"logo|wordmark|coat.of.arms|flag|seal|icon|emblem|signature|signage|map_of|"
    r"locator|loc_map|plan_of|floor.plan|floorplan|blueprint|diagram|chart|graph|"
    r"svg$|\.pdf$|poster|brochure|document|letter|form|plaque|"
    # Specific inappropriate matches surfaced in earlier runs:
    r"auschwitz|birkenau|replica_of|arbeit_macht_frei|holocaust_victims|"
    r"concentration_camp|gas_chamber|crematori",
    re.I,
)

# Keywords that strongly suggest an exterior building shot (big positive).
EXTERIOR_RE = re.compile(
    r"exterior|facade|fassade|building|entrance|front|outside|aerial|"
    r"from_(?:above|outside|the)|street|facing|wide_shot",
    re.I,
)

# Keywords that mark interior / artifact / specimen shots (negative).
INTERIOR_RE = re.compile(
    r"ceiling|detail|interior|gallery_(?:floor|wall)|wall|close.?up|"
    r"specimen|skeleton|fossil|artifact|sculpture|painting|portrait_of|"
    r"statue|bust|exhibit_|installation|turrell",
    re.I,
)


def http_get_json(url, retries=5):
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            return json.loads(urllib.request.urlopen(req, timeout=30).read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and i < retries - 1:
                wait = 10 * (i + 1)
                print(f"    [HTTP {e.code}, waiting {wait}s]", flush=True)
                time.sleep(wait)
                continue
            raise


def wiki_page_images(title):
    api = (
        "https://en.wikipedia.org/w/api.php?action=query&format=json"
        f"&prop=images&imlimit=60&titles={urllib.parse.quote(title)}"
    )
    data = http_get_json(api)
    pages = data["query"]["pages"]
    page = next(iter(pages.values()))
    return [im["title"].replace("File:", "") for im in page.get("images", [])]


def commons_info(filename):
    api = (
        "https://commons.wikimedia.org/w/api.php?action=query&format=json"
        "&prop=imageinfo&iiprop=url|size|mime|extmetadata&iiurlwidth=1600"
        f"&titles={urllib.parse.quote('File:' + filename)}"
    )
    data = http_get_json(api)
    page = next(iter(data["query"]["pages"].values()))
    if "missing" in page or "invalid" in page:
        return None
    ii = (page.get("imageinfo") or [{}])[0]
    ext = ii.get("extmetadata", {})
    credit_html = ext.get("Artist", {}).get("value", "") or ""
    credit = re.sub(r"<[^>]+>", "", credit_html).strip()
    lic = ext.get("LicenseShortName", {}).get("value", "") or ""
    return {
        "url": ii.get("thumburl") or ii.get("url"),
        "width": ii.get("thumbwidth") or ii.get("width"),
        "height": ii.get("thumbheight") or ii.get("height"),
        "mime": ii.get("mime", ""),
        "credit_text": credit,
        "license": lic,
    }


def score_photo(filename, info):
    """Higher is better. -1 means disqualified."""
    if JUNK_RE.search(filename):
        return -1
    mime = (info.get("mime") or "").lower()
    if not mime.startswith("image/"):
        return -1
    if "svg" in mime:
        return -1
    w, h = info.get("width") or 0, info.get("height") or 0
    if w < 900 or h < 600:
        return -1
    aspect = w / max(h, 1)
    # Strongly prefer landscape; penalize tall portraits.
    if aspect < 0.9:
        return -1  # too portrait-oriented for a hero
    score = w * h  # bigger is better among landscapes
    # bonus for ideal landscape ratios (3:2 to 16:9)
    if 1.3 <= aspect <= 2.0:
        score += 1_000_000
    # big bonus for exterior / building keywords
    if EXTERIOR_RE.search(filename):
        score += 5_000_000
    # heavy penalty for interior / specimen / artifact photos
    if INTERIOR_RE.search(filename):
        score -= 3_000_000
    return score


def pick_hero(title):
    files = wiki_page_images(title)
    print(f"  {len(files)} images on page", flush=True)
    candidates = []
    for fn in files:
        try:
            info = commons_info(fn)
        except Exception as e:
            print(f"    skip {fn}: {e}", flush=True)
            continue
        if not info or not info.get("url"):
            continue
        s = score_photo(fn, info)
        if s > 0:
            candidates.append((s, fn, info))
        time.sleep(0.5)  # polite
    if not candidates:
        return None
    candidates.sort(key=lambda x: -x[0])
    _, fn, info = candidates[0]
    return {"file": fn, **info}


def format_credit(info):
    bits = []
    credit = (info.get("credit_text") or "").strip()
    if credit and len(credit) < 80:
        bits.append(credit)
    lic = (info.get("license") or "").strip()
    if lic:
        bits.append(lic)
    bits.append("via Wikimedia Commons")
    return " · ".join(bits)


def main():
    import os
    # FORCE_SLUGS=slug1,slug2 processes those specific slugs even if their hero
    # isn't a logo (e.g. to re-run after the picker landed on a bad photo).
    force = set((os.environ.get("FORCE_SLUGS") or "").split(","))
    force.discard("")

    changed = 0
    skipped = 0
    for mf in sorted(MUSEUMS.glob("*.json")):
        slug = mf.stem
        d = json.load(open(mf))
        hero = d.get("hero_image") or ""
        if not LOGO_RE.search(hero) and slug not in force:
            continue
        print(f"\n=== {slug}", flush=True)

        if slug in OVERRIDES:
            fn, credit = OVERRIDES[slug]
            try:
                info = commons_info(fn)
            except Exception as e:
                print(f"  override lookup failed: {e}", flush=True)
                skipped += 1
                continue
            if not info or not info.get("url"):
                print(f"  override file missing", flush=True)
                skipped += 1
                continue
            d["hero_image"] = info["url"]
            d["photo_credit"] = credit
        else:
            title = WIKI_TITLE.get(slug, d["name"].replace(" ", "_"))
            try:
                pick = pick_hero(title)
            except Exception as e:
                print(f"  wiki fetch failed: {e}", flush=True)
                skipped += 1
                continue
            if not pick:
                print(f"  no suitable photo on wiki page", flush=True)
                skipped += 1
                continue
            d["hero_image"] = pick["url"]
            d["photo_credit"] = format_credit(pick)

        with open(mf, "w") as f:
            json.dump(d, f, indent=2, ensure_ascii=False)
        print(f"  ✓ {d['hero_image'][:80]}", flush=True)
        print(f"    credit: {d['photo_credit']}", flush=True)
        changed += 1
        time.sleep(1.5)

    print(f"\n\nReplaced {changed} logo heroes. Skipped {skipped}.", flush=True)
    sys.exit(0 if changed > 0 else 1)


if __name__ == "__main__":
    main()
