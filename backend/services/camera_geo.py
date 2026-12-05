"""Where is a camera? A first guess from IP geolocation, made when the camera is added.

* A camera with a public IP / hostname: that address is looked up ("camera_ip").
* A webcam on this computer, a video file, or a camera on the local network (192.168.x.x, …):
  private addresses cannot be looked up, but the camera is at this site, so the site's own public
  IP is looked up instead ("site_ip").

IP geolocation is city-level: the point is often kilometres off (in Bangladesh many ISPs map to
central Dhaka). It is stored with geo_source + geo_accuracy_m so the dashboard says "approximate",
and it never replaces a position someone set by hand or this computer's own location (browser).

GEOIP_PROVIDER: ipwho (default, https://ipwho.is) | ipinfo (https://ipinfo.io, GEOIP_TOKEN optional)
| off (no lookups: air-gapped sites). The lookup sends the camera's / this site's public IP to that
service. GEOIP_TIMEOUT (s, default 4).
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import time
import urllib.parse
from typing import Optional

import requests

logger = logging.getLogger(__name__)

IP_ACCURACY_M = 25_000.0          # what a city-level IP fix is worth, honestly
SELF_TTL_S = 3600                 # this site's public IP rarely changes
_cache: dict = {}                 # ip ("" = self) → (time, result)


def host_of(source: Optional[str]) -> Optional[str]:
    """Network host of a camera source; None for a local device (index / device:<id>) or a file."""
    s = str(source or "").strip()
    if not s or s.isdigit() or s.startswith("device:"):
        return None
    if "://" in s:
        p = urllib.parse.urlparse(s)
        if p.scheme in ("file",):
            return None
        return p.hostname or None
    try:                                    # a bare IP / hostname[:port]
        ipaddress.ip_address(s)
        return s
    except ValueError:
        pass
    if "/" in s or s.lower().endswith((".mp4", ".avi", ".mov", ".mkv")):
        return None                         # a file path
    return s.split(":")[0] or None


def _resolve(host: str) -> Optional[str]:
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        return socket.gethostbyname(host)
    except OSError:
        return None


def is_public(ip: Optional[str]) -> bool:
    try:
        return ipaddress.ip_address(ip).is_global
    except (TypeError, ValueError):
        return False


def _provider() -> str:
    return os.getenv("GEOIP_PROVIDER", "ipwho").strip().lower()


def _query(ip: str) -> dict:
    """One lookup of `ip` ("" = the caller's own public IP). {lat, lng, location, ip} or {error}."""
    provider = _provider()
    timeout = float(os.getenv("GEOIP_TIMEOUT", "4"))
    if provider == "ipinfo":
        token = os.getenv("GEOIP_TOKEN", "")
        url = f"https://ipinfo.io/{ip + '/' if ip else ''}json"
        r = requests.get(url, params={"token": token} if token else None, timeout=timeout)
        d = r.json()
        if "loc" not in d:
            return {"error": (d.get("error") or {}).get("message") if isinstance(d.get("error"), dict) else "no location"}
        lat, lng = (float(v) for v in d["loc"].split(","))
        place = ", ".join(x for x in (d.get("city"), d.get("region"), d.get("country")) if x)
        return {"lat": lat, "lng": lng, "location": place, "ip": d.get("ip")}
    r = requests.get(f"https://ipwho.is/{ip}", timeout=timeout)
    d = r.json()
    if not d.get("success") or d.get("latitude") is None:
        return {"error": d.get("message") or "no location"}
    place = ", ".join(x for x in (d.get("city"), d.get("region"), d.get("country")) if x)
    return {"lat": float(d["latitude"]), "lng": float(d["longitude"]), "location": place, "ip": d.get("ip")}


def lookup(ip: str = "") -> dict:
    if _provider() == "off":
        return {"error": "IP geolocation is off (GEOIP_PROVIDER=off)"}
    hit = _cache.get(ip)
    if hit and time.time() - hit[0] < SELF_TTL_S:
        return dict(hit[1])
    try:
        res = _query(ip)
    except Exception as e:  # noqa: BLE001 - offline, blocked, bad JSON: no guess, never a crash
        logger.warning("IP geolocation failed: %s", e)
        return {"error": f"lookup failed: {e.__class__.__name__}"}
    if "error" not in res:
        _cache[ip] = (time.time(), res)
    return dict(res)


def locate_source(source: Optional[str]) -> dict:
    """Best IP guess for a camera with this source.
    → {lat, lng, location, ip, geo_source: camera_ip|site_ip, geo_accuracy_m} or {error, ...}."""
    host = host_of(source)
    ip = _resolve(host) if host else None
    if ip and is_public(ip):
        res, how = lookup(ip), "camera_ip"
    else:
        res, how = lookup(""), "site_ip"       # local device / file / LAN camera: it is where this site is
    res["host"] = host
    res["private"] = bool(host) and not (ip and is_public(ip))
    if "error" in res:
        return res
    res["geo_source"] = how
    res["geo_accuracy_m"] = IP_ACCURACY_M
    return res
