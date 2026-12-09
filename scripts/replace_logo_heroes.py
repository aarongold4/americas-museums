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

# Hand-picked overrides. Value is list of candidates tried in order.
# Each is (filename, credit). First existing file wins.
OVERRIDES = {
    "national-portrait-gallery": [
        ("Frederick Douglass (circa 1879) (cropped).jpg",
         "Frederick Douglass, ca. 1879, by George Kendall Warren · Public domain · via Wikimedia Commons"),
    ],
    # USHMM: hand-pick a known exterior shot. The automated picker keeps
    # surfacing collection artifacts (Auschwitz replica gate, propaganda
    # poster, Arbeit Macht Frei, Railroad Car, cafe) because the museum's
    # Commons category is full of exhibit items, not building photos.
    "united-states-holocaust-memorial-museum": [
        ("US Holocaust Memorial Museum.jpg",
         "via Wikimedia Commons"),
        ("U.S. Holocaust Memorial Museum, Washington DC.jpg",
         "via Wikimedia Commons"),
        ("United States Holocaust Memorial Museum entrance.jpg",
         "via Wikimedia Commons"),
        ("United States Holocaust Memorial Museum 2007.jpg",
         "via Wikimedia Commons"),
        # Eisenhower quote carved on exterior wall — iconic & verified via search
        ("Eisenhower quote - U.S. Holocaust Memorial Museum.JPG",
         "Eisenhower quote on the exterior of the United States Holocaust Memorial Museum · CC BY-SA 3.0 · via Wikimedia Commons"),
    ],
    # La Brea Tar Pits: picker landed on a Hollywood NARA archival photo (unrelated).
    # GCP_night_1 is the George C. Page Museum (the on-site museum) lit up at night.
    "la-brea-tar-pits-and-museum": [
        ("Lake Pit, La Brea Tar Pits, Hancock Park.jpg",
         "La Brea Tar Pits · via Wikimedia Commons"),
        ("La Brea Tar Pits Lake.jpg",
         "La Brea Tar Pits · via Wikimedia Commons"),
        ("GCP night 1.jpg",
         "George C. Page Museum at La Brea Tar Pits · via Wikimedia Commons"),
    ],
}

# Commons categories to prefer over the Wikipedia article's image set.
# Museum categories have more real exterior shots than the small set a
# Wikipedia article uses, and the category contents are curated.
COMMONS_CATEGORIES = {
    # USHMM's main category contains lots of exhibit/artifact photos (even
    # antisemitic propaganda the museum displays); target the building-only
    # subcategory instead. Fall through to the main category if it doesn't exist.
    "united-states-holocaust-memorial-museum": [
        "Exterior of United States Holocaust Memorial Museum",
        "United States Holocaust Memorial Museum building",
        "Buildings of the United States Holocaust Memorial Museum",
    ],
    "national-museum-of-african-american-music": "National Museum of African American Music",
    "oregon-historical-society-museum": "Oregon Historical Society",
    "field-museum": [
        "Exterior of Field Museum of Natural History",
        "Field Museum of Natural History (building)",
        "Field Museum of Natural History",
    ],
    "art-institute-of-chicago": [
        "Art Institute of Chicago (building)",
        "Exterior of the Art Institute of Chicago",
    ],
    "legion-of-honor": [
        "Exterior of Palace of the Legion of Honor",
        "Palace of the Legion of Honor",
    ],
    "de-young-museum": "M. H. de Young Memorial Museum",
    "museum-of-pop-culture": "Museum of Pop Culture",
    "museum-of-flight": "Museum of Flight",
    "la-brea-tar-pits-and-museum": [
        "La Brea Tar Pits",
        "George C. Page Museum",
    ],
    "glbt-historical-society-museum": "GLBT Historical Society",
}

LOGO_RE = re.compile(r"logo|wordmark|svg$", re.I)
JUNK_RE = re.compile(
    r"logo|wordmark|coat.of.arms|flag|seal|icon|emblem|signature|signage|map_of|"
    r"locator|loc_map|plan_of|floor.plan|floorplan|blueprint|diagram|chart|graph|"
    r"svg$|\.pdf$|poster|brochure|document|letter|form|plaque|"
    # Specific inappropriate matches surfaced in earlier runs:
    r"auschwitz|birkenau|replica_of|arbeit_macht_frei|holocaust_victims|"
    r"concentration_camp|gas_chamber|crematori|propaganda|antisemit|"
    r"anti.?jew|anti.?semit|yellow_star|yellow_badge|swastik|nazi_|_nazi|"
    r"racial_|lynching|segregat|slave_|hate_|hate\.",
    re.I,
)

# Keywords that strongly suggest an exterior building shot (big positive).
EXTERIOR_RE = re.compile(
    r"exterior|facade|fassade|building|entrance|front|outside|aerial|"
    r"from_(?:above|outside|the)|street|facing|wide_shot",
    re.I,
)

# Per-slug REQUIRED filename patterns. When set, only files whose underscore-
# normalized name matches the pattern are eligible. Lets us pin picks to actual
# building/exterior shots for museums whose categories contain lots of their
# own collection objects (USHMM holds historical artifacts; Field holds
# specimens; NMAAM's building shots live under its address).
REQUIRE_NAME = {
    "united-states-holocaust-memorial-museum": re.compile(
        r"ushmm|us_holocaust|united_states_holocaust|holocaust_(?:memorial|museum)",
        re.I,
    ),
    "field-museum": re.compile(
        r"field_museum(?!_barylamda|_cave)",  # include "Field_Museum" but not specimen patterns
        re.I,
    ),
    "national-museum-of-african-american-music": re.compile(
        r"nmaam|african.?american.?music|fifth.and.broadway",
        re.I,
    ),
}


# Keywords that mark interior / artifact / specimen shots (negative).
INTERIOR_RE = re.compile(
    r"ceiling|detail|interior|gallery_(?:floor|wall)|wall|close.?up|"
    r"specimen|skeleton|fossil|artifact|sculpture|painting|portrait_of|"
    r"statue|bust|exhibit_|installation|turrell|barylamda|dinosaur|"
    r"cave_bear|mammoth|mastodon|tyrannosaurus|t.?rex|triceratops|"
    r"saber.?tooth|dire_wolf|fmnh_[A-Z]|amnh_[A-Z]|"
    r"propaganda|antisemit|antisemitism|anti.?jew|yellow_star|yellow_badge|"
    r"hate|nazi|holocaust_victims|ghetto|deportation|pogrom|camp_|"
    r"arbeit_macht_frei|arbeit macht frei|concentration_camp|"
    r"ambrotype|daguerreotype|woodcut|engraving|lithograph|postcard|"
    r"document|manuscript|book_cover|page_1|lcf_",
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
    # Wikipedia's API returns titles with spaces; Commons URLs use underscores.
    # Normalize to underscores so regex patterns match both.
    name_norm = filename.replace(" ", "_")
    if JUNK_RE.search(name_norm):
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
    if EXTERIOR_RE.search(name_norm):
        score += 5_000_000
    # heavy penalty for interior / specimen / artifact photos
    if INTERIOR_RE.search(name_norm):
        score -= 3_000_000
    return score


def commons_category_files(category):
    """List files directly under a Commons category."""
    api = (
        "https://commons.wikimedia.org/w/api.php?action=query&format=json"
        "&list=categorymembers&cmtype=file&cmlimit=100"
        f"&cmtitle={urllib.parse.quote('Category:' + category)}"
    )
    data = http_get_json(api)
    return [m["title"].replace("File:", "") for m in data.get("query", {}).get("categorymembers", [])]


def rank_files(filenames, require=None):
    """Score a list of Commons filenames and return the best (fn, info) or None.
    If `require` is a compiled regex, only files whose underscore-normalized
    filename matches are eligible."""
    candidates = []
    for fn in filenames:
        if require is not None and not require.search(fn.replace(" ", "_")):
            continue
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
        time.sleep(0.4)  # polite
    if not candidates:
        return None
    candidates.sort(key=lambda x: -x[0])
    _, fn, info = candidates[0]
    return {"file": fn, **info}


def pick_hero(title, category=None, require=None):
    """Pick best photo. Try each Commons category in order (list or single string);
    museum categories have more real exterior shots than the Wikipedia article's
    small image set. Fall back to the Wikipedia article's images.
    `require` is a compiled regex — only files whose name matches are eligible."""
    cats = []
    if category:
        cats = category if isinstance(category, list) else [category]
    for cat in cats:
        try:
            cat_files = commons_category_files(cat)
            print(f"  {len(cat_files)} files in Commons category '{cat}'", flush=True)
            if cat_files:
                pick = rank_files(cat_files, require=require)
                if pick:
                    return pick
        except Exception as e:
            print(f"  category '{cat}' lookup failed ({e})", flush=True)
    # If a name requirement is set, also try a Commons search (broader than one category)
    if require is not None:
        try:
            query = title.replace("_", " ") + " building exterior"
            search_api = (
                "https://commons.wikimedia.org/w/api.php?action=query&format=json"
                "&generator=search&gsrnamespace=6&gsrlimit=30"
                f"&gsrsearch={urllib.parse.quote(query + ' filemime:image/jpeg')}"
                "&prop=imageinfo&iiprop=url"
            )
            data = http_get_json(search_api)
            search_files = [p["title"].replace("File:", "")
                           for p in data.get("query", {}).get("pages", {}).values()]
            print(f"  {len(search_files)} files via Commons search '{query}'", flush=True)
            if search_files:
                pick = rank_files(search_files, require=require)
                if pick:
                    return pick
        except Exception as e:
            print(f"  Commons search failed: {e}", flush=True)
    print(f"  falling back to wiki page images", flush=True)
    files = wiki_page_images(title)
    print(f"  {len(files)} images on wiki page", flush=True)
    return rank_files(files, require=require)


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

        used_override = False
        if slug in OVERRIDES:
            for fn, credit in OVERRIDES[slug]:
                try:
                    info = commons_info(fn)
                except Exception as e:
                    print(f"  override '{fn}' lookup failed: {e}", flush=True)
                    continue
                if info and info.get("url"):
                    d["hero_image"] = info["url"]
                    d["photo_credit"] = credit
                    used_override = True
                    print(f"  override ✓ {fn}", flush=True)
                    break
                else:
                    print(f"  override '{fn}' missing on Commons", flush=True)

        if not used_override:
            title = WIKI_TITLE.get(slug, d["name"].replace(" ", "_"))
            category = COMMONS_CATEGORIES.get(slug)
            require = REQUIRE_NAME.get(slug)
            try:
                pick = pick_hero(title, category=category, require=require)
            except Exception as e:
                print(f"  wiki fetch failed: {e}", flush=True)
                skipped += 1
                continue
            if not pick:
                print(f"  no suitable photo found", flush=True)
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
