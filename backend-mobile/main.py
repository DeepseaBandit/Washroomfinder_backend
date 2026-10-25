#main.py
import asyncio
import hashlib
import hmac
import io
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import cloudinary
import cloudinary.uploader
import httpx
from bson import ObjectId
from bson.errors import InvalidId
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel
from pymongo import ReturnDocument

load_dotenv()
db = AsyncIOMotorClient(os.environ["MONGO_URL"])["toilets"]

# ---------- Admin config (set these in Render > Environment) ----------
ADMIN_USER = os.environ.get("ADMIN_USER", "")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "")
ADMIN_SECRET = os.environ.get("ADMIN_SECRET") or ADMIN_PASS  # signs login tokens
TOKEN_TTL = 12 * 3600  # a login lasts 12 hours
MAX_PHOTO_BYTES = 10 * 1024 * 1024

cloudinary.config(
    cloud_name=os.environ.get("CLOUDINARY_CLOUD_NAME", ""),
    api_key=os.environ.get("CLOUDINARY_API_KEY", ""),
    api_secret=os.environ.get("CLOUDINARY_API_SECRET", ""),
    secure=True,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.places.create_index([("location", "2dsphere")])
    yield


app = FastAPI(lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"],
                   allow_methods=["*"], allow_headers=["*"])


# ---------- Admin auth ----------
def _sign(exp: str) -> str:
    return hmac.new(ADMIN_SECRET.encode(), exp.encode(), hashlib.sha256).hexdigest()


def make_token() -> str:
    exp = str(int(time.time()) + TOKEN_TTL)
    return f"{exp}.{_sign(exp)}"


def require_admin(authorization: str = Header(default="")):
    token = authorization.removeprefix("Bearer ").strip()
    exp, _, sig = token.partition(".")
    if (
        not ADMIN_SECRET
        or not exp.isdigit()
        or not hmac.compare_digest(sig.encode(), _sign(exp).encode())
        or int(exp) < time.time()
    ):
        raise HTTPException(401, "Admin login required")


class LoginIn(BaseModel):
    username: str
    password: str


@app.post("/admin/login")
async def admin_login(b: LoginIn):
    if not ADMIN_USER or not ADMIN_PASS:
        raise HTTPException(503, "Admin login is not configured on the server")
    ok_user = hmac.compare_digest(b.username.encode(), ADMIN_USER.encode())
    ok_pass = hmac.compare_digest(b.password.encode(), ADMIN_PASS.encode())
    if not (ok_user and ok_pass):
        await asyncio.sleep(1)  # slows down password guessing
        raise HTTPException(401, "Wrong username or password")
    return {"token": make_token()}


# ---------- Models ----------
class Review(BaseModel):
    rating: float | None = None
    date: str | None = None  # "2025-07-23"
    text: str = ""


class PlaceIn(BaseModel):
    name: str
    lat: float
    lng: float
    type: str = "other"
    fee: int = 0
    hours: str = ""
    open_to_public: str = "yes"
    accessible: bool = False
    water: bool = False
    soap: bool = False
    men_separate: bool = False
    women_separate: bool = False
    cleanliness: float | None = None
    photo_url: str = ""
    maps_url: str = ""
    address: str = ""
    phone: str = ""
    reviews: list[Review] = []
    notes: str = ""


class PlaceUpdate(BaseModel):
    """Only the fields you send are changed."""
    name: str | None = None
    type: str | None = None
    fee: int | None = None
    hours: str | None = None
    open_to_public: str | None = None
    accessible: bool | None = None
    water: bool | None = None
    soap: bool | None = None
    men_separate: bool | None = None
    women_separate: bool | None = None
    cleanliness: float | None = None
    photo_url: str | None = None  # comma separated links
    address: str | None = None
    phone: str | None = None
    notes: str | None = None


def _out(d: dict) -> dict:
    d["id"] = str(d.pop("_id"))
    d.setdefault("reviews", [])
    return d


def _oid(pid: str) -> ObjectId:
    try:
        return ObjectId(pid)
    except (InvalidId, TypeError):
        raise HTTPException(404, "Place not found")


# ---------- Public endpoints ----------
@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/places/nearby")
async def nearby(lat: float, lng: float, radius: int = 3000, limit: int = 1000):
    cursor = db.places.find({"location": {"$near": {
        "$geometry": {"type": "Point", "coordinates": [lng, lat]},
        "$maxDistance": radius}}}).limit(limit)
    return [_out(d) async for d in cursor]


# ---------- Admin endpoints (need a login token) ----------
@app.post("/places", dependencies=[Depends(require_admin)])
async def add_place(p: PlaceIn):
    doc = p.model_dump(exclude={"lat", "lng"})
    doc["location"] = {"type": "Point", "coordinates": [p.lng, p.lat]}
    doc["last_checked_at"] = datetime.now(timezone.utc)
    res = await db.places.insert_one(doc)
    return {"id": str(res.inserted_id)}


@app.put("/admin/places/{pid}", dependencies=[Depends(require_admin)])
async def update_place(pid: str, p: PlaceUpdate):
    changes = p.model_dump(exclude_unset=True)
    if "name" in changes and not (changes["name"] or "").strip():
        raise HTTPException(400, "Name cannot be empty")
    if "name" in changes:
        changes["name"] = changes["name"].strip()
    changes["last_checked_at"] = datetime.now(timezone.utc)
    doc = await db.places.find_one_and_update(
        {"_id": _oid(pid)}, {"$set": changes},
        return_document=ReturnDocument.AFTER,
    )
    if not doc:
        raise HTTPException(404, "Place not found")
    return _out(doc)


@app.post("/admin/places/{pid}/photos", dependencies=[Depends(require_admin)])
async def add_photo(pid: str, file: UploadFile = File(...)):
    oid = _oid(pid)
    place = await db.places.find_one({"_id": oid})
    if not place:
        raise HTTPException(404, "Place not found")

    data = await file.read()
    if not data:
        raise HTTPException(400, "Empty file")
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(413, "Photo is larger than 10 MB")

    try:
        result = await asyncio.to_thread(
            cloudinary.uploader.upload,
            io.BytesIO(data),
            folder="toilets",
            public_id=f"{pid}_{int(time.time() * 1000)}",
            resource_type="image",
        )
    except Exception as e:
        raise HTTPException(502, f"Photo upload failed: {e}")

    links = [u.strip() for u in (place.get("photo_url") or "").split(",") if u.strip()]
    links.append(result["secure_url"])
    doc = await db.places.find_one_and_update(
        {"_id": oid},
        {"$set": {"photo_url": ",".join(links),
                  "last_checked_at": datetime.now(timezone.utc)}},
        return_document=ReturnDocument.AFTER,
    )
    return _out(doc)


# ---------- Routing ----------
ROUTE_BASE = "https://routing.openstreetmap.de"
UA = {"User-Agent": "WashroomFinder/0.1 (snehodeep.das@gmail.com)"}
_lock = asyncio.Lock()
_last_call = 0.0
_cache: dict = {}  # key -> (timestamp, result)


async def _osrm(profile: str, a_lat, a_lng, b_lat, b_lng):
    global _last_call
    key = (profile, round(a_lat, 4), round(a_lng, 4), round(b_lat, 4), round(b_lng, 4))
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 600:  # reuse results for 10 minutes
        return hit[1]

    url = f"{ROUTE_BASE}/routed-{profile}/route/v1/driving/{a_lng},{a_lat};{b_lng},{b_lat}"
    async with _lock:  # the public server allows about 1 request per second
        wait = 1.05 - (time.monotonic() - _last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        async with httpx.AsyncClient(timeout=15, headers=UA) as client:
            r = await client.get(url, params={"overview": "full", "geometries": "geojson"})
        _last_call = time.monotonic()

    if r.status_code != 200:
        raise HTTPException(502, f"Routing service error ({r.status_code})")
    data = r.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise HTTPException(404, f"No {profile} route found")

    route = data["routes"][0]
    result = {
        "distance_km": round(route["distance"] / 1000, 2),
        "duration_min": max(1, round(route["duration"] / 60)),
        "geometry": [[lat, lng] for lng, lat in route["geometry"]["coordinates"]],
    }
    _cache[key] = (time.time(), result)
    return result


@app.get("/route")
async def route(from_lat: float, from_lng: float, to_lat: float, to_lng: float):
    foot = await _osrm("foot", from_lat, from_lng, to_lat, to_lng)
    car = await _osrm("car", from_lat, from_lng, to_lat, to_lng)
    return {"foot": foot, "car": car}


@app.get("/route/{profile}")
async def route_leg(profile: str, from_lat: float, from_lng: float, to_lat: float, to_lng: float):
    if profile not in ("foot", "car"):
        raise HTTPException(404, "Unknown profile")
    return await _osrm(profile, from_lat, from_lng, to_lat, to_lng)