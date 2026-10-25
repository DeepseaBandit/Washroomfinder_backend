"""Import places + reviews into MongoDB.

Two CSV files, joined by Place ID (reviews."Place ID" == places."ID"):

  toilets_places_cleaned.csv
    ID, Name, Type, Latitude, Longitude, Fee, Hours, Open to public?,
    Accessible, Water, Soap, Separate for Men?, Separate for Women?,
    Cleanliness(1-5), Photo link, Date checked, Address, Phone

  toilet_reviews_cleaned.csv
    Review ID, Place ID, Place, Rating, Date, Text

Usage:
  python import_places.py                      # import with default file names
  python import_places.py places.csv reviews.csv
  python import_places.py --dry-run            # parse and report, touch nothing
  python import_places.py --prune              # also delete places (that came from
                                               # an earlier import) missing from this file

Re-running is safe: places are upserted by survey_id (the CSV "ID"), and each
place's reviews list is rebuilt from the reviews CSV.
"""
import csv
import io
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone

args = [a for a in sys.argv[1:] if not a.startswith("--")]
DRY_RUN = "--dry-run" in sys.argv
PRUNE = "--prune" in sys.argv
PLACES_CSV = args[0] if len(args) > 0 else "toilets_places_cleaned.csv"
REVIEWS_CSV = args[1] if len(args) > 1 else "toilet_reviews_cleaned.csv"

NA_VALUES = {"", "na", "n/a", "nan", "none", "-", "?"}
IMAGE_RE = re.compile(
    r"(\.(jpe?g|png|webp|gif|heic)(\?.*)?$)|res\.cloudinary\.com|googleusercontent\.com",
    re.I,
)


# ---------- small helpers ----------
def clean(v):
    return str(v or "").replace("\xa0", " ").strip()


def is_na(v):
    return clean(v).lower() in NA_VALUES


def tri(v):
    """'Yes' -> True, 'No' -> False, 'NA' / blank -> None (unknown).
    The app shows None as '?', so unknown is never mistaken for 'No'."""
    s = clean(v).lower()
    if s in ("yes", "y", "true", "1"):
        return True
    if s in ("no", "n", "false", "0"):
        return False
    return None


def to_float(v):
    """'3.4' -> 3.4,  'NA' / '' -> None.  Result is clamped to 0..5."""
    if is_na(v):
        return None
    try:
        return max(0.0, min(5.0, float(clean(v))))
    except ValueError:
        return None


def to_fee(v):
    """'Free', 'NA', '' -> 0.   'Rs 5', '5' -> 5."""
    m = re.search(r"\d+", clean(v))
    return int(m.group()) if m else 0


def to_checked(v):
    s = clean(v)
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def to_review_date(v):
    """Keep reviews dates as 'YYYY-MM-DD' strings (what the app displays)."""
    s = clean(v)
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def split_links(v):
    return [x for x in re.split(r"[,\s]+", clean(v)) if x]


def read_rows(path):
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise SystemExit(f"Could not decode {path}. Re-save it as CSV UTF-8.")
    delimiter = "\t" if "\t" in text.split("\n", 1)[0] else ","
    return list(csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter))


# ---------- build documents ----------
def load_reviews(path):
    """-> ({place_id: [review, ...] newest first}, skipped_count)"""
    by_place = defaultdict(list)
    skipped = 0
    for row in read_rows(path):
        pid = clean(row.get("Place ID"))
        rating = to_float(row.get("Rating"))
        if not pid or rating is None:
            skipped += 1
            continue
        by_place[pid].append({
            "review_id": clean(row.get("Review ID")),
            "rating": rating,
            "date": to_review_date(row.get("Date")),
            "text": clean(row.get("Text")),
        })
    for lst in by_place.values():
        lst.sort(key=lambda r: r["date"] or "", reverse=True)  # newest first
    return by_place, skipped


def build_place(row, reviews):
    pid = clean(row["ID"])
    name = clean(row["Name"])
    lat = float(row["Latitude"])
    lng = float(row["Longitude"])
    if not pid:
        raise ValueError("empty ID")
    if not name:
        raise ValueError("empty name")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise ValueError("latitude/longitude out of range")

    links = split_links(row.get("Photo link"))
    photos = [u for u in links if IMAGE_RE.search(u)]
    maps = next((u for u in links if "google.com/maps" in u), "")

    return {
        "survey_id": pid,
        "name": name,
        "type": clean(row.get("Type")).lower() or "other",
        "location": {"type": "Point", "coordinates": [lng, lat]},  # lng first
        "fee": to_fee(row.get("Fee")),
        "hours": "" if is_na(row.get("Hours")) else clean(row.get("Hours")),
        "open_to_public": clean(row.get("Open to public?")).lower() or "yes",
        "accessible": tri(row.get("Accessible")),
        "water": tri(row.get("Water")),
        "soap": tri(row.get("Soap")),
        "men_separate": tri(row.get("Separate for Men?")),
        "women_separate": tri(row.get("Separate for Women?")),
        "cleanliness": to_float(row.get("Cleanliness(1-5)")),
        "maps_url": maps,
        "last_checked_at": to_checked(row.get("Date checked")),
        "reviews": reviews,
        "address": "" if is_na(row.get("Address")) else clean(row.get("Address")),
        "phone": "" if is_na(row.get("Phone")) else clean(row.get("Phone")),
    }, photos


def main():
    reviews_by_place, bad_reviews = load_reviews(REVIEWS_CSV)
    place_rows = read_rows(PLACES_CSV)

    ops, seen_ids = [], []
    skipped = attached = places_with_reviews = with_photos = 0
    for row in place_rows:
        try:
            pid = clean(row["ID"])
            doc, photos = build_place(row, reviews_by_place.get(pid, []))
        except Exception as e:
            skipped += 1
            print(f"Skipped place row {row.get('ID')}: {e}")
            continue

        update = {"$set": doc}
        # Photos: only real image links are stored. Photos added from the admin
        # panel are never wiped by a re-import.
        if photos:
            doc["photo_url"] = ",".join(photos)
            with_photos += 1
        else:
            update["$setOnInsert"] = {"photo_url": "", "notes": ""}

        seen_ids.append(doc["survey_id"])
        attached += len(doc["reviews"])
        places_with_reviews += 1 if doc["reviews"] else 0
        ops.append((doc["survey_id"], update))

    orphan_ids = set(reviews_by_place) - set(seen_ids)
    orphans = sum(len(reviews_by_place[i]) for i in orphan_ids)

    if not DRY_RUN:
        from dotenv import load_dotenv
        from pymongo import MongoClient, UpdateOne

        load_dotenv()
        db = MongoClient(os.environ["MONGO_URL"])["toilets"]
        if ops:
            db.places.bulk_write(
                [UpdateOne({"survey_id": sid}, upd, upsert=True) for sid, upd in ops]
            )
        if PRUNE:
            res = db.places.delete_many(
                {"survey_id": {"$exists": True, "$nin": seen_ids}}
            )
            print(f"Pruned {res.deleted_count} old places not in this file")

    print(
        f"{'[dry run] ' if DRY_RUN else ''}"
        f"Places: {len(ops)} imported, {skipped} skipped | "
        f"Reviews: {attached} attached to {places_with_reviews} places, "
        f"{orphans} orphaned (Place ID not in places file), "
        f"{bad_reviews} unusable | "
        f"Real photo links: {with_photos}"
    )


if __name__ == "__main__":
    main()