#!/usr/bin/env python3
"""Resolve a live, globally usable __hdnea__ cookie from ordered feeds."""
from __future__ import annotations

import base64
import json
import os
import re
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, Optional

IST = timezone(timedelta(hours=5, minutes=30))

PRIMARY_URL = "https://allinonereborn2.online/jstrweb2/cookies.json"
SONU_URL = "https://sonujson-v7.pages.dev/Data/sports.json"
BINGE_URL = "https://binge-giotv.pages.dev/data/id.json"
STB_PLUS_URL = "https://jiobkl.ytzinadabaad.workers.dev"
#PREMIUM_URL = "https://premiumplugx.top/jiostb/mjelo.php?view=raw"
#PREMIUM_URL = "https://jtvplusm3u.knvh02v9pi6dct.workers.dev/playlist.m3u"
PREMIUM_URL = "https://gojo.knvh02v9pi6dct.workers.dev/m3u"
LITTLECODER_URL = "https://littlecoder.dev/Web/pl.php"
STREAM4LIV_URL = "https://stream4liv.netlify.app/api/channels?compact=1"


JSON_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36"
)
TIMEOUT = 30
PREMIUM_TIMEOUT = 60
SKEW_SECONDS = 60
EXP_RE = re.compile(r"(?:^|~)exp=(\d+)(?:~|$)")
ACL_RE = re.compile(r"(?:^|~)acl=([^~]+)(?:~|$)")
GLOBAL_ACLS = frozenset({"/*", "*", "/bpk-tv/*"})


def littlecoder_headers() -> dict[str, str]:
    auth = (os.environ.get("LITTLECODER_AUTH") or "").strip() or "sfx_w0rk3r_s3cr3t_2024"
    return {
        "Accept": "*/*",
        "Origin": "https://sflexzio.pages.dev",
        "Referer": "https://sflexzio.pages.dev/",
        "X-SF-Worker-Auth": auth,
    }


# Named overlay/cookie feeds. JSON lists and M3U playlists both work.
# Add ("name", url) or ("name", url, headers_dict_or_callable).
CHANNEL_FEEDS = (
    ("stream4liv", STREAM4LIV_URL),
    ("littlecoder", LITTLECODER_URL, littlecoder_headers),
    # ("binge-giotv", BINGE_URL),
    # ("sonujson", SONU_URL),
    ("stbplus", STB_PLUS_URL),
)


def _normalize_feed(row: object) -> tuple[str, str, dict[str, str]]:
    if isinstance(row, dict):
        name = str(row.get("name") or "").strip().lower()
        url = str(row.get("url") or "").strip()
        extra = row.get("headers") or {}
    else:
        items = tuple(row)  # type: ignore[arg-type]
        name = str(items[0]).strip().lower() if items else ""
        url = str(items[1]).strip() if len(items) > 1 else ""
        extra = items[2] if len(items) > 2 else {}
    if callable(extra):
        extra = extra() or {}
    headers = {
        str(key): str(value).strip()
        for key, value in dict(extra).items()
        if str(value).strip()
    }
    return name, url, headers


def iter_channel_feeds() -> list[tuple[str, str, dict[str, str]]]:
    feeds: list[tuple[str, str, dict[str, str]]] = []
    for row in CHANNEL_FEEDS:
        name, url, headers = _normalize_feed(row)
        if name and url:
            feeds.append((name, url, headers))
    return feeds


def feed_spec(name: str) -> Optional[tuple[str, dict[str, str]]]:
    for key, url, headers in iter_channel_feeds():
        if key == name:
            return url, headers
    return None


def _build_source_aliases() -> dict[str, Optional[str]]:
    aliases: dict[str, Optional[str]] = {
        "": None,
        "auto": None,
        "global": "global",
        "default": "global",
        "meta": "global",
        "allinonereborn": "global",
        "premium": "premiumplugx",
        "premiumplugx": "premiumplugx",
    }
    for name, _url, _headers in iter_channel_feeds():
        if not name:
            continue
        aliases[name] = name
        aliases[name.replace("-", "")] = name
        aliases[name.replace("_", "")] = name
        aliases[name.replace("-", "_")] = name
        head = re.split(r"[-_]", name)[0]
        if head and head not in aliases:
            aliases[head] = name
        if name.endswith("json") and len(name) > 4:
            aliases.setdefault(name[:-4], name)
    return aliases


SOURCE_ALIASES = _build_source_aliases()
AUTO_OVERLAY_NAME_RE = re.compile(r"^(zee\b|star\s*sports)", re.I)
_PACKS: dict[str, "PremiumPack"] = {}


class CookieUnavailable(ValueError):
    """Feeds responded, but no live cookie with a global ACL was found."""


class ResolvedCookie(NamedTuple):
    cookie: str
    source: str
    last_updated: str
    expires_at: int


class PremiumOverride(NamedTuple):
    cookie: str
    url: str
    slug: str
    expires_at: int
    license_key: str = ""
    user_agent: str = ""
    referer: str = ""
    origin: str = ""
    name: str = ""
    tvg_id: str = ""


SLUG_RE = re.compile(
    r"/bpk-tv/([^/]+)/|/([^/]+)/index\.(?:mpd|m3u8)|/([^/]+)/master\.(?:mpd|m3u8)",
    re.I,
)
VARIANT_RE = re.compile(r"_(MOB|BTS|WV_DRM|STB)$", re.I)
COOKIE_RE = re.compile(
    r"(__hdnea__=st=\d+~exp=\d+~acl=[^~\s]+~hmac=[0-9a-fA-F]+)"
)
GENERATED_RE = re.compile(r"Generated\s+(.+?)\s*$", re.I)
TVG_NAME_RE = re.compile(r'tvg-name="([^"]+)"', re.I)
TVG_ID_RE = re.compile(r'tvg-id="([^"]+)"', re.I)
PAIR_RE = re.compile(r"\b([0-9a-fA-F]{32}):([0-9a-fA-F]{32})\b")
CLEARKEYS_RE = re.compile(r"#\s*clearkeys\b", re.I)


def fetch_text(
    url: str,
    timeout: int = TIMEOUT,
    headers: Optional[dict[str, str]] = None,
) -> str:
    request_headers = {"User-Agent": JSON_UA}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as error:
        reason = str(getattr(error, "reason", error))
        if "CERTIFICATE_VERIFY_FAILED" not in reason and "certificate verify failed" not in reason:
            raise
        print(f"   SSL verify failed for {url}; retrying without verify")
        insecure = ssl._create_unverified_context()
        with urllib.request.urlopen(request, timeout=timeout, context=insecure) as response:
            return response.read().decode("utf-8", errors="replace")


def fetch_json(url: str) -> object:
    return json.loads(fetch_text(url))


def cookie_from_value(value: object) -> str:
    cookie = str(value or "").strip()
    return cookie if cookie.startswith("__hdnea__=") else ""


def cookie_expiry(cookie: str, explicit: object = None) -> Optional[int]:
    if explicit is not None and str(explicit).strip():
        try:
            return int(explicit)
        except (TypeError, ValueError):
            pass
    match = EXP_RE.search(cookie)
    return int(match.group(1)) if match else None


def cookie_acl(cookie: str) -> str:
    match = ACL_RE.search(cookie)
    return match.group(1) if match else ""


def is_global_acl(cookie: str) -> bool:
    return cookie_acl(cookie) in GLOBAL_ACLS


def cookie_expire_value(item: dict) -> object:
    return item.get("cookie_expire") or item.get("cookie_expires")


def cookie_covers_url(cookie: str, url: str) -> bool:
    """Path-locked ACLs may only ride on the matching stream path."""
    if not cookie:
        return False
    if is_global_acl(cookie):
        return True
    acl = cookie_acl(cookie)
    if not acl:
        return False
    prefix = acl.rstrip("*")
    path = urllib.parse.urlsplit(unwrap_stream_url(url)).path
    return bool(prefix) and path.startswith(prefix)


def json_channel_rows(data: object) -> tuple[str, list[dict]]:
    if isinstance(data, list):
        return "", [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return "", []
    last_updated = str(data.get("last_updated") or data.get("updatedAt") or "").strip()
    rows = data.get("channels") or data.get("data") or data.get("items") or []
    if not isinstance(rows, list):
        return last_updated, []
    return last_updated, [item for item in rows if isinstance(item, dict)]


def json_tvg_id(item: dict) -> str:
    raw_id = str(item.get("raw_id") or item.get("rawId") or "").strip()
    if raw_id:
        return raw_id
    tid = str(item.get("id") or item.get("channel_id") or "").strip()
    if tid.lower().startswith("jio-") and len(tid) > 4:
        return tid.split("-", 1)[1].strip()
    return tid


def json_license_key(item: dict) -> str:
    sportlink = item.get("sportlink")
    if isinstance(sportlink, list):
        sportlink = ",".join(str(part) for part in sportlink if part)
    for raw in (
        item.get("licenseKey"),
        item.get("license_key"),
        sportlink,
    ):
        normalized = normalize_license_key(str(raw or ""))
        if normalized:
            return normalized
    key_id = str(item.get("keyId") or item.get("key_id") or "").strip().lower()
    key = str(item.get("key") or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{32}", key_id) and re.fullmatch(r"[0-9a-f]{32}", key):
        return f"{key_id}:{key}"
    return ""


def is_live(cookie: str, explicit: object = None) -> bool:
    expires_at = cookie_expiry(cookie, explicit)
    return expires_at is not None and expires_at > time.time() + SKEW_SECONDS


def _usable(cookie: str, explicit: object = None) -> Optional[int]:
    """Return expiry if the cookie is live and not path-locked; else None."""
    if not cookie or not is_live(cookie, explicit) or not is_global_acl(cookie):
        return None
    return cookie_expiry(cookie, explicit)


def _fmt_ist(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, IST).strftime("%d %b %Y, %I:%M:%S %p IST")


def _from_primary(data: object) -> Optional[ResolvedCookie]:
    if not isinstance(data, list):
        return None
    last_updated = next(
        (str(item.get("last_updated", "")).strip() for item in data
         if isinstance(item, dict) and "last_updated" in item),
        "",
    )
    for item in data:
        if not isinstance(item, dict):
            continue
        cookie = cookie_from_value(item.get("cookie"))
        expires_at = _usable(cookie)
        if cookie and expires_at is not None:
            return ResolvedCookie(cookie, "allinonereborn", last_updated, expires_at)
        if cookie and is_live(cookie) and not is_global_acl(cookie):
            print(f"   skip primary path ACL {cookie_acl(cookie)}")
    return None


def _from_channel_feed(source: str, data: object) -> Optional[ResolvedCookie]:
    last_updated, rows = json_channel_rows(data)
    if not rows:
        return None
    skipped_acl = 0
    skipped_expired = 0
    latest_exp = 0
    candidates: list[tuple[int, str]] = []
    for item in rows:
        cookie = cookie_from_value(item.get("cookie"))
        if not cookie:
            continue
        explicit = cookie_expire_value(item)
        exp = cookie_expiry(cookie, explicit)
        if exp:
            latest_exp = max(latest_exp, exp)
        if not is_live(cookie, explicit):
            skipped_expired += 1
            continue
        expires_at = _usable(cookie, explicit)
        if expires_at is None:
            skipped_acl += 1
            continue
        candidates.append((expires_at, cookie))
    now_ist = datetime.now(IST).strftime("%d %b %Y, %I:%M:%S %p IST")
    exp_ist = _fmt_ist(latest_exp) if latest_exp else "unknown"
    print(
        f"   {source}: {skipped_expired} expired, "
        f"{skipped_acl} path-locked, {len(candidates)} global "
        f"(last_updated={last_updated}; now={now_ist}; latest_exp={exp_ist})"
    )
    if not candidates:
        return None
    expires_at, cookie = max(candidates, key=lambda row: row[0])
    return ResolvedCookie(cookie, source, last_updated, expires_at)


def resolve_cookie() -> ResolvedCookie:
    try:
        resolved = _from_primary(fetch_json(PRIMARY_URL))
        if resolved:
            return resolved
        print("   primary cookie missing, expired, or path-locked")
    except (OSError, ValueError, json.JSONDecodeError, urllib.error.URLError) as error:
        print(f"   primary cookie feed failed ({error})")

    for source, url, headers in iter_channel_feeds():
        print(f"   trying {source} fallback")
        try:
            resolved = _global_from_named_feed(source, url, headers)
        except (OSError, ValueError, json.JSONDecodeError, urllib.error.URLError) as error:
            print(f"   {source} feed failed ({error})")
            continue
        if resolved:
            return resolved

    names = ", ".join(["allinonereborn", *(name for name, _url, _headers in iter_channel_feeds())])
    raise CookieUnavailable(
        f"no live __hdnea__ cookie with a global ACL (/* or /bpk-tv/*) in {names}"
    )


def stream_slug(url: str) -> str:
    match = SLUG_RE.search(url)
    if not match:
        return ""
    return next((group for group in match.groups() if group), "")


def slug_core(slug: str) -> str:
    core = VARIANT_RE.sub("", slug)
    return re.sub(r"[^a-z0-9]", "", core.lower())


def norm_name(name: str) -> str:
    text = (name or "").lower().replace("&", "and").replace("+", "plus")
    return re.sub(r"[^a-z0-9]", "", text)


def name_keys(name: str) -> list[str]:
    key = norm_name(name)
    if not key:
        return []
    keys = [key]
    stripped = re.sub(r"(uhd|fhd|hd)$", "", key)
    if stripped and stripped != key:
        keys.append(stripped)
    return keys


def is_auto_overlay_channel(name: str, url: str = "") -> bool:
    """Star Sports and Zee fail on the global token; overlay those by default."""
    if AUTO_OVERLAY_NAME_RE.search((name or "").strip()):
        return True
    core = slug_core(stream_slug(url))
    return core.startswith("zee") or core.startswith("starsports")


def resolve_entry_source(entry: dict) -> str:
    raw = str(
        entry.get("cookieSource")
        or entry.get("tokenSource")
        or entry.get("source")
        or ""
    ).strip().lower()
    if raw in SOURCE_ALIASES:
        mapped = SOURCE_ALIASES[raw]
        if mapped:
            return mapped
    elif raw:
        return SOURCE_ALIASES.get(raw, raw)
    name = str(entry.get("name") or "")
    url = str(entry.get("url") or entry.get("mpd") or "")
    if is_auto_overlay_channel(name, url):
        return "premiumplugx"
    return "global"


def _overlay_score(match: PremiumOverride) -> tuple[int, int]:
    """Prefer multi-key jiopl packs over single-key MOB rows."""
    keys = match.license_key.count(":") if match.license_key else 0
    host = urllib.parse.urlsplit(match.url or "").netloc.lower()
    is_pl = 1 if "jiotvpllive" in host else 0
    return (keys, is_pl)


def overlay_match(entry: dict, stream_url: str, source: str = ""):
    """Return a live pack row (url+cookie+keys) for this catalog channel."""
    name = str(entry.get("name") or "")
    channel_id = str(entry.get("id") or "")
    preferred = source if source and source != "global" else "premiumplugx"
    order = [preferred, *(item for item in overlay_source_names() if item != preferred)]
    best = None
    best_source = preferred
    best_score = (-1, -1)
    for candidate in order:
        pack = load_source_pack(candidate)
        match = pack.lookup(stream_url, name, channel_id)
        if not match or not match.license_key:
            continue
        score = _overlay_score(match)
        if score > best_score:
            best = match
            best_source = candidate
            best_score = score
            if best_score[0] >= 2 and best_score[1] == 1:
                break
    if best:
        return best, best_source
    return None, preferred


def unwrap_stream_url(url: str, base_url: str = "") -> str:
    """Turn worker /proxy?url= wrappers back into the real CDN URL."""
    raw = (url or "").strip()
    if not raw:
        return ""
    base = (base_url or PREMIUM_URL or "").strip()
    if raw.startswith("/") and base:
        raw = urllib.parse.urljoin(base.rstrip("/") + "/", raw.lstrip("/"))
    parsed = urllib.parse.urlsplit(raw)
    query = urllib.parse.parse_qs(parsed.query)
    for key in ("url", "u", "src", "stream"):
        inner = (query.get(key) or [""])[0].strip()
        if inner.startswith("http"):
            return unwrap_stream_url(urllib.parse.unquote(inner))
    path = urllib.parse.unquote(parsed.path or "")
    marker = "/proxy/"
    if marker in path:
        tail = path.split(marker, 1)[1]
        if tail.startswith("http"):
            return unwrap_stream_url(tail)
    return raw


def _clean_premium_url(line: str, base_url: str = "") -> str:
    url = unwrap_stream_url(line.strip(), base_url)
    if "|cookie=" in url:
        url = url.split("|cookie=", 1)[0]
    if "?__hdnea__=" in url:
        url = url.split("?__hdnea__=", 1)[0]
    if "&__hdnea__=" in url:
        url = url.split("&__hdnea__=", 1)[0]
    return url.rstrip("?&")


def _b64url_hex(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    try:
        data = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except Exception:
        return ""
    return data.hex()


def normalize_license_key(value: str) -> str:
    """Accept hex kid:key, JWK JSON, or `# clearkeys` comments. Return hex pairs."""
    text = (value or "").strip()
    if not text:
        return ""
    pairs = PAIR_RE.findall(text)
    if pairs:
        return ",".join(f"{kid.lower()}:{secret.lower()}" for kid, secret in pairs)
    blob = text
    if "license_key=" in blob:
        blob = blob.split("license_key=", 1)[1].strip()
    if blob.startswith("{") or '"keys"' in blob:
        try:
            payload = json.loads(blob)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            out: list[str] = []
            for item in payload.get("keys") or []:
                if not isinstance(item, dict):
                    continue
                kid = _b64url_hex(str(item.get("kid") or item.get("key_id") or ""))
                secret = _b64url_hex(str(item.get("k") or item.get("key") or ""))
                if len(kid) == 32 and len(secret) == 32:
                    out.append(f"{kid}:{secret}")
            if out:
                return ",".join(out)
    return ""


def _extinf_name(line: str) -> str:
    named = TVG_NAME_RE.search(line)
    if named:
        return named.group(1).strip()
    comma = line.rfind(",")
    return line[comma + 1 :].strip() if comma >= 0 else ""


def _extinf_id(line: str) -> str:
    match = TVG_ID_RE.search(line)
    return match.group(1).strip() if match else ""


def _apply_stream_headers(value: str, pending: dict[str, str]) -> None:
    for key, raw in urllib.parse.parse_qsl(value, keep_blank_values=True):
        lowered = key.lower()
        if lowered == "cookie":
            cookie = cookie_from_value(raw)
            if cookie:
                pending["cookie"] = cookie
        elif lowered in {"user-agent", "user_agent"}:
            if raw.strip():
                pending["ua"] = raw.strip()
        elif lowered == "referer":
            if raw.strip():
                pending["referer"] = raw.strip()
        elif lowered == "origin":
            if raw.strip():
                pending["origin"] = raw.strip()


def _cookie_start(cookie: str) -> int:
    match = re.search(r"(?:^|~)st=(\d+)(?:~|$)", cookie)
    return int(match.group(1)) if match else 0


def _parse_premium_m3u(
    text: str, base_url: str = ""
) -> tuple[str, dict[str, PremiumOverride], int]:
    header_updated = ""
    pending = {
        "cookie": "",
        "license": "",
        "ua": "",
        "referer": "",
        "origin": "",
        "name": "",
        "id": "",
    }
    skipped_expired = 0
    by_slug: dict[str, PremiumOverride] = {}

    def reset_pending() -> None:
        pending.update(
            cookie="", license="", ua="", referer="", origin="", name="", id=""
        )

    def remember_license(raw: str) -> None:
        normalized = normalize_license_key(raw)
        if normalized:
            pending["license"] = normalized

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not header_updated:
            generated = GENERATED_RE.search(line)
            if generated:
                header_updated = generated.group(1).strip()
        if line.startswith("#EXTINF"):
            name = _extinf_name(line)
            tvg_id = _extinf_id(line)
            if name:
                pending["name"] = name
            if tvg_id:
                pending["id"] = tvg_id
            continue
        if line.startswith("http"):
            url = _clean_premium_url(line, base_url)
            slug = stream_slug(url)
            cookie_match = COOKIE_RE.search(line)
            cookie = cookie_from_value(
                cookie_match.group(1) if cookie_match else pending["cookie"]
            )
            extras = (
                pending["license"],
                pending["ua"],
                pending["referer"],
                pending["origin"],
                pending["name"],
                pending["id"],
            )
            tvg_id = pending["id"]
            reset_pending()
            if not cookie:
                continue
            if not slug:
                slug = f"id-{tvg_id}" if tvg_id else ""
            if not slug:
                continue
            if not is_live(cookie):
                skipped_expired += 1
                continue
            expires_at = cookie_expiry(cookie) or 0
            previous = by_slug.get(slug.lower())
            if previous and previous.expires_at >= expires_at:
                continue
            by_slug[slug.lower()] = PremiumOverride(
                cookie, url, slug, expires_at, *extras
            )
            continue
        lower = line.lower()
        if "license_key=" in lower:
            remember_license(line.split("license_key=", 1)[1].strip())
            continue
        if CLEARKEYS_RE.search(line):
            remember_license(line)
            continue
        if "stream_headers=" in lower:
            _apply_stream_headers(line.split("stream_headers=", 1)[1].strip(), pending)
            continue
        if lower.startswith("#extvlcopt:http-user-agent="):
            pending["ua"] = line.split("=", 1)[1].strip()
            continue
        if lower.startswith("#extvlcopt:http-referrer="):
            pending["referer"] = line.split("=", 1)[1].strip()
            continue
        if lower.startswith("#extvlcopt:http-cookie="):
            cookie = cookie_from_value(line.split("=", 1)[1].strip())
            if cookie:
                pending["cookie"] = cookie
            continue
        if lower.startswith("#extvlcopt:http-extra-headers=") and "origin:" in lower:
            origin_at = lower.rfind("origin:")
            pending["origin"] = line[origin_at + len("origin:"):].strip()
            continue
        if line.startswith("#EXTHTTP:"):
            try:
                payload = json.loads(line.split(":", 1)[1])
            except json.JSONDecodeError:
                payload = {}
            if isinstance(payload, dict):
                pending["origin"] = str(payload.get("Origin") or pending["origin"])
                pending["referer"] = str(payload.get("Referer") or pending["referer"])
                ua = str(payload.get("User-Agent") or payload.get("user-agent") or "").strip()
                if ua:
                    pending["ua"] = ua
                cookie = cookie_from_value(payload.get("Cookie") or payload.get("cookie"))
                if cookie:
                    pending["cookie"] = cookie
            continue
        cookie_match = COOKIE_RE.search(line)
        if cookie_match:
            pending["cookie"] = cookie_match.group(1)
    latest_st = max((_cookie_start(item.cookie) for item in by_slug.values()), default=0)
    last_updated = _fmt_ist(latest_st) if latest_st else header_updated
    return last_updated, by_slug, skipped_expired


def overlay_source_names() -> tuple[str, ...]:
    names = ["premiumplugx"]
    for name, _url, _headers in iter_channel_feeds():
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _looks_like_m3u(text: str) -> bool:
    head = text.lstrip()[:4000].lower()
    return head.startswith("#extm3u") or "#extinf:" in head or "#kodiprop:" in head


def _feed_cache_path(source: str) -> Path:
    safe = re.sub(r"[^a-z0-9]+", "-", source.lower()).strip("-") or "feed"
    root = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
    return Path(root) / f"iptvjson-{safe}.cache"


def _fetch_feed_text(
    source: str, url: str, headers: Optional[dict[str, str]] = None
) -> str:
    cache = _feed_cache_path(source)
    if cache.exists():
        print(f"   using cached {source} snapshot ({cache})")
        return cache.read_text(encoding="utf-8")
    text = fetch_text(url, timeout=PREMIUM_TIMEOUT, headers=headers)
    cache.write_text(text, encoding="utf-8")
    return text


def _pack_from_m3u(source: str, text: str, base_url: str = "") -> PremiumPack:
    last_updated, by_slug, skipped_expired = _parse_premium_m3u(text, base_url)
    latest_exp = max((item.expires_at for item in by_slug.values()), default=0)
    now_ist = datetime.now(IST).strftime("%d %b %Y, %I:%M:%S %p IST")
    exp_ist = _fmt_ist(latest_exp) if latest_exp else "unknown"
    print(
        f"   {source}: {len(by_slug)} live path cookies, "
        f"{skipped_expired} expired "
        f"(last_updated={last_updated}; now={now_ist}; latest_exp={exp_ist})"
    )
    return PremiumPack(last_updated, by_slug)


def _pack_from_json(source: str, data: object) -> PremiumPack:
    last_updated, rows = json_channel_rows(data)
    if not rows:
        print(f"   {source} feed is not a JSON channel list")
        return PremiumPack("", {})
    skipped_expired = 0
    skipped_acl = 0
    by_slug: dict[str, PremiumOverride] = {}
    for item in rows:
        cookie = cookie_from_value(item.get("cookie"))
        stream = _clean_premium_url(
            str(item.get("url") or item.get("stream_url") or item.get("mpd") or "")
        )
        slug = stream_slug(stream)
        tvg_id = json_tvg_id(item)
        if not cookie:
            continue
        if not slug:
            slug = f"id-{tvg_id}" if tvg_id else ""
        if not slug:
            continue
        explicit = cookie_expire_value(item)
        if not is_live(cookie, explicit):
            skipped_expired += 1
            continue
        if not cookie_covers_url(cookie, stream):
            skipped_acl += 1
            continue
        expires_at = cookie_expiry(cookie, explicit) or 0
        previous = by_slug.get(slug.lower())
        if previous and previous.expires_at >= expires_at:
            continue
        license_key = json_license_key(item)
        by_slug[slug.lower()] = PremiumOverride(
            cookie,
            stream,
            slug,
            expires_at,
            license_key,
            str(item.get("userAgent") or item.get("user_agent") or "").strip(),
            "",
            "",
            str(item.get("name") or ""),
            tvg_id,
        )
    latest_exp = max((item.expires_at for item in by_slug.values()), default=0)
    now_ist = datetime.now(IST).strftime("%d %b %Y, %I:%M:%S %p IST")
    exp_ist = _fmt_ist(latest_exp) if latest_exp else "unknown"
    print(
        f"   {source}: {len(by_slug)} live path cookies, "
        f"{skipped_expired} expired, {skipped_acl} path-locked mismatch "
        f"(last_updated={last_updated}; now={now_ist}; latest_exp={exp_ist})"
    )
    return PremiumPack(last_updated, by_slug)


def load_named_feed(
    source: str, url: str, headers: Optional[dict[str, str]] = None
) -> PremiumPack:
    print(f"   trying {source} per-channel overlay")
    try:
        text = _fetch_feed_text(source, url, headers)
    except (OSError, urllib.error.URLError) as error:
        print(f"   {source} feed failed ({error})")
        return PremiumPack("", {})
    if _looks_like_m3u(text):
        return _pack_from_m3u(source, text, url)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        print(f"   {source} feed is not M3U or JSON ({error})")
        return PremiumPack("", {})
    return _pack_from_json(source, data)


def _global_from_named_feed(
    source: str, url: str, headers: Optional[dict[str, str]] = None
) -> Optional[ResolvedCookie]:
    pack = load_named_feed(source, url, headers)
    _PACKS[source] = pack
    global_ones = [item for item in pack.by_slug.values() if is_global_acl(item.cookie)]
    if global_ones:
        chosen = max(global_ones, key=lambda item: item.expires_at)
        return ResolvedCookie(chosen.cookie, source, pack.last_updated, chosen.expires_at)
    try:
        text = _fetch_feed_text(source, url, headers)
        if _looks_like_m3u(text):
            return None
        return _from_channel_feed(source, json.loads(text))
    except (OSError, ValueError, json.JSONDecodeError, urllib.error.URLError):
        return None


class PremiumPack:
    def __init__(self, last_updated: str, by_slug: dict[str, PremiumOverride]) -> None:
        self.last_updated = last_updated
        self.by_slug = by_slug
        self.by_core: dict[str, PremiumOverride] = {}
        self.by_name: dict[str, PremiumOverride] = {}
        self.by_id: dict[str, PremiumOverride] = {}
        for item in by_slug.values():
            core = slug_core(item.slug)
            if core and not item.slug.lower().startswith("id-"):
                previous = self.by_core.get(core)
                if not previous or item.expires_at > previous.expires_at:
                    self.by_core[core] = item
            for key in name_keys(item.name):
                previous = self.by_name.get(key)
                if not previous or item.expires_at > previous.expires_at:
                    self.by_name[key] = item
            tvg_id = (item.tvg_id or "").strip()
            if tvg_id:
                previous = self.by_id.get(tvg_id)
                if not previous or item.expires_at > previous.expires_at:
                    self.by_id[tvg_id] = item

    def lookup(
        self, url: str, name: str = "", channel_id: str = ""
    ) -> Optional[PremiumOverride]:
        cid = (channel_id or "").strip()
        if cid:
            found = self.by_id.get(cid)
            if found:
                return found
        slug = stream_slug(url)
        if slug:
            found = self.by_slug.get(slug.lower()) or self.by_core.get(slug_core(slug))
            if found:
                return found
        for key in name_keys(name):
            found = self.by_name.get(key)
            if found:
                return found
        return None

    def fallback_cookie(self) -> str:
        """Only a live global ACL cookie is safe on unmatched channels."""
        global_ones = [item for item in self.by_slug.values() if is_global_acl(item.cookie)]
        if not global_ones:
            print("   unmatched fallback: no live global ACL cookie; unmatched rows stay skipped")
            return ""
        chosen = max(global_ones, key=lambda item: item.expires_at)
        print(
            f"   unmatched fallback: global ACL from {chosen.slug} "
            f"exp={_fmt_ist(chosen.expires_at)}"
        )
        return chosen.cookie

    def stamp(self) -> str:
        lines = [f"premiumplugx\n{self.last_updated}"]
        for slug, item in sorted(self.by_slug.items()):
            lines.append(f"{slug} {item.cookie}")
        return "\n".join(lines) + "\n"

    def overlay_stamp(self) -> str:
        lines = [f"premiumplugx-overlay\n{self.last_updated}"]
        for slug, item in sorted(self.by_slug.items()):
            if is_auto_overlay_channel(item.name, item.url):
                lines.append(f"{slug} {item.cookie}")
        return "\n".join(lines) + "\n"


def load_premium_overrides() -> PremiumPack:
    return load_named_feed("premiumplugx", PREMIUM_URL)


def load_json_overrides(source: str, url: str) -> PremiumPack:
    return load_named_feed(source, url)


def load_source_pack(source: str) -> PremiumPack:
    mapped = SOURCE_ALIASES.get(source, source) or source
    cached = _PACKS.get(mapped)
    if cached is not None:
        return cached
    if mapped == "premiumplugx":
        pack = load_named_feed("premiumplugx", PREMIUM_URL)
    else:
        spec = feed_spec(mapped)
        if spec:
            pack = load_named_feed(mapped, spec[0], spec[1])
        else:
            print(f"   unknown cookieSource {source!r}; no overlay pack")
            pack = PremiumPack("", {})
    _PACKS[mapped] = pack
    return pack
