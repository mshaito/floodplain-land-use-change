"""Floodplain land-use change analysis, adapted from the H2I Lab Colab notebook."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import zipfile
from pathlib import Path

import cdsapi
import ee
import folium
import gdown
import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
import requests
import rioxarray  # Registers the xarray .rio accessor.
import streamlit as st
import xarray as xr
from folium.plugins import Draw
from rasterio.features import geometry_mask, shapes
from rasterio.warp import Resampling, reproject, transform_bounds
from shapely.geometry import mapping, shape
from streamlit_folium import st_folium

# Same source datasets and seven generalized land-cover classes as the notebook.
GFP_COLLECTION = "projects/sat-io/open-datasets/GFPLAIN250"
USGS_LOOKUP = (
    "https://drive.google.com/file/d/1C_0bSvaPMj_7u3qhNitBQUb-F0mOPxRs/view?usp=drive_link"
)
NLCD_BASE = "https://www.mrlc.gov/downloads/sciweb1/shared/mrlc/data-bundles/"
CDS_URL = "https://cds.climate.copernicus.eu/api"
GRID_CRS = "EPSG:6933"  # Equal-area, usable globally between 86°S and 86°N.
GRID_SCALE = 250
NODATA_CHANGE = 255

SOURCES = {
    "USGS": (1941, 2000),
    "NLCD": (1985, 2025),
    "ESA": (1992, 2022),
}
CLASS_NAMES = {
    1: "Water / ice",
    2: "Developed",
    3: "Barren",
    4: "Forest",
    5: "Shrub / herbaceous",
    6: "Agriculture",
    7: "Wetlands",
}
# Map raw codes simultaneously (not by repeatedly modifying the same array).
RECLASS = {
    "USGS": {
        1: 1, 2: 2, 3: 2, 4: 2, 5: 2, 6: 2, 7: 3, 8: 4, 9: 4,
        10: 4, 11: 5, 12: 5, 13: 6, 14: 5, 15: 7, 16: 7, 17: 1,
    },
    "NLCD": {
        11: 1, 12: 1, 21: 2, 22: 2, 23: 2, 24: 2, 31: 3,
        41: 4, 42: 4, 43: 4, 51: 5, 52: 5, 71: 5,
        81: 6, 82: 6, 90: 7, 95: 7,
    },
    "ESA": {
        10: 6, 11: 6, 12: 6, 20: 6, 30: 6, 40: 6,
        50: 4, 60: 4, 61: 4, 62: 4, 70: 4, 71: 4, 72: 4,
        80: 4, 81: 4, 82: 4, 90: 4, 100: 4,
        110: 5, 120: 5, 121: 5, 122: 5, 130: 5, 140: 5,
        150: 5, 151: 5, 152: 5, 153: 5, 160: 4, 170: 4,
        180: 7, 190: 2, 200: 3, 201: 3, 202: 3, 210: 1, 220: 1,
    },
}


def setting(name, default=""):
    """Read a Streamlit secret or environment variable without requiring a secrets file."""
    try:
        value = st.secrets.get(name)
        if value is not None:
            return value
    except (FileNotFoundError, st.errors.StreamlitSecretNotFoundError):
        pass
    return os.environ.get(name, default)


@st.cache_resource
def ee_lock():
    # Earth Engine's Python client has process-global initialization state.
    return threading.RLock()


# A public error reference identifies the failing stage without revealing a key,
# signed URL, project identifier, or raw Google error to visitors.
EE_LOG = logging.getLogger("fpluc.earth_engine")
EE_HINTS = {
    "EE-101": "Set EE_PROJECT to an Earth Engine-registered project ID.",
    "EE-102": "EE_SERVICE_ACCOUNT_JSON is not a complete, valid service-account JSON document.",
    "EE-103": "The JSON key could not be loaded. Verify the private key is intact and belongs to the service account.",
    "EE-104": "No usable server credentials found. Configure EE_SERVICE_ACCOUNT_JSON or authorized application default credentials.",
    "EE-105": "Google rejected the service-account token. Verify the account and key are enabled and valid.",
    "EE-106": "Enable the Earth Engine API for the configured project.",
    "EE-107": "Register the configured project for Earth Engine and verify its eligibility.",
    "EE-108": "Check the service account's Earth Engine Resource Viewer and Service Usage Consumer permissions.",
    "EE-109": "The configured Google Cloud project is invalid or not accessible.",
    "EE-110": "A Google quota or rate limit was reached. Review the project quotas.",
    "EE-199": "Earth Engine connection failed for an unclassified reason; verify project access and service health.",
}


class EarthEngineConnectionError(RuntimeError):
    """Public error with a non-secret diagnostic reference."""

    def __init__(self, code):
        self.code = code
        super().__init__(
            "The floodplain data service is temporarily unavailable. "
            "Please try again later or contact the app administrator. "
            f"Reference: {code}."
        )


def service_account_info():
    service_json = setting("EE_SERVICE_ACCOUNT_JSON")
    if not service_json:
        return None
    info = json.loads(service_json) if isinstance(service_json, str) else dict(service_json)
    if not isinstance(info, dict) or info.get("type") != "service_account":
        raise ValueError("Invalid service-account document")
    if any(not isinstance(info.get(field), str) or not info[field].strip()
           for field in ("client_email", "private_key", "token_uri")):
        raise ValueError("Required credential fields missing")
    return info


def configured_ee_project():
    """Read only owner-controlled configuration, never visitor input."""
    project = str(setting("EE_PROJECT", "")).strip()
    if project:
        return project
    try:
        info = service_account_info()
        return str(info.get("project_id", "")).strip() if info else ""
    except (ValueError, TypeError, KeyError):
        return ""


def classify_ee_error(exc, stage):
    # Inspect provider text only in memory. Never log or expose the raw exception.
    if stage == "project":
        return "EE-101"
    if stage == "parse":
        return "EE-102"
    if stage == "key":
        return "EE-103"
    msg = str(exc).lower()
    if any(phrase in msg for phrase in (
        "service_disabled", "api has not been used", "api is disabled",
        "earth engine api is not enabled", "enable the earth engine api",
        "api has not been enabled",
    )):
        return "EE-106"
    if any(phrase in msg for phrase in (
        "not registered", "not signed up", "not enabled for earth engine",
        "earth engine registration", "not authorized to use earth engine",
    )):
        return "EE-107"
    if any(phrase in msg for phrase in (
        "invalid_grant", "invalid jwt", "invalid signature", "account has been deleted",
        "account disabled", "unauthenticated", "invalid credentials",
    )) or type(exc).__name__ == "RefreshError":
        return "EE-105"
    if any(phrase in msg for phrase in (
        "quota", "rate limit", "resource_exhausted", "too many requests", "429",
    )):
        return "EE-110"
    if any(phrase in msg for phrase in (
        "serviceusage.services.use", "permission_denied", "permission denied",
        "does not have permission", "forbidden", "403",
    )):
        return "EE-108"
    if any(phrase in msg for phrase in (
        "project not found", "project does not exist", "invalid project", "invalid consumer",
        "consumer_invalid", "project is not found",
    )):
        return "EE-109"
    if (type(exc).__name__ == "DefaultCredentialsError" or
            any(phrase in msg for phrase in (
                "default credentials", "please authorize access", "earthengine authenticate",
                "no credentials", "could not find credentials",
            ))):
        return "EE-104"
    return "EE-199"


def initialize_ee(project):
    """Connect silently with owner credentials; never prompt a visitor to sign in."""
    stage = "project"
    try:
        if not project.strip():
            raise ValueError("Missing server project")
        stage = "parse"
        info = service_account_info()
        if info:
            stage = "key"
            credentials = ee.ServiceAccountCredentials(
                info["client_email"], key_data=json.dumps(info)
            )
            stage = "connect"
            ee.Initialize(credentials=credentials, project=project.strip())
        else:
            # Local development / servers with existing application default credentials.
            stage = "connect"
            ee.Initialize(project=project.strip())
    except Exception as exc:
        code = classify_ee_error(exc, stage)
        EE_LOG.warning("Earth Engine initialization failed [%s]. %s", code, EE_HINTS[code])
        raise EarthEngineConnectionError(code) from None


def normalized_aoi(gdf):
    if gdf.empty:
        raise ValueError("The boundary contains no features.")
    if gdf.crs is None:
        raise ValueError("The boundary has no coordinate reference system. Supply its .prj file.")
    gdf = gdf.to_crs("EPSG:4326")
    gdf = gdf.loc[gdf.geometry.notna() & ~gdf.geometry.is_empty].copy()
    if gdf.empty or not gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"]).all():
        raise ValueError("The study boundary must contain polygon or multipolygon features.")
    if not gdf.geometry.is_valid.all():
        raise ValueError("The boundary contains invalid geometry. Repair it in a GIS and upload again.")
    # Dissolve all features, so multi-feature AOIs use their entire extent.
    geom = gdf.geometry.union_all()
    west, south, east, north = geom.bounds
    if not (-180 <= west < east <= 180 and -86 <= south < north <= 86):
        raise ValueError("This analysis requires a valid boundary within 86°S–86°N.")
    if east - west > 180:
        raise ValueError("Boundaries crossing the antimeridian must be split into separate analyses.")
    return gpd.GeoDataFrame({"name": ["Study area"]}, geometry=[geom], crs="EPSG:4326")


def load_uploaded_aoi(uploads):
    """Read a zipped shapefile, multiple shapefile parts, or GeoJSON."""
    with tempfile.TemporaryDirectory(prefix="aoi_") as temp:
        root = Path(temp)
        if len(uploads) == 1 and uploads[0].name.lower().endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(uploads[0].getvalue())) as archive:
                # Use safe basenames, and only shapefile components.
                for member in archive.infolist():
                    name = Path(member.filename).name
                    if not member.is_dir() and name.lower().endswith(
                        (".shp", ".dbf", ".shx", ".prj", ".cpg", ".fix", ".qix", ".sbn", ".sbx", ".shp.xml")
                    ):
                        with archive.open(member) as src, (root / name).open("wb") as dst:
                            shutil.copyfileobj(src, dst)
        else:
            for uploaded in uploads:
                (root / Path(uploaded.name).name).write_bytes(uploaded.getvalue())

        candidates = [p for p in root.iterdir() if p.suffix.lower() in (".shp", ".geojson", ".json")]
        if len(candidates) != 1:
            raise ValueError("Upload exactly one complete shapefile or one GeoJSON file.")
        path = candidates[0]
        if path.suffix.lower() == ".shp":
            parts = {p.name.lower() for p in root.iterdir()}
            missing = [ext for ext in (".dbf", ".shx", ".prj") if (path.stem + ext).lower() not in parts]
            if missing:
                raise ValueError("Missing shapefile components: " + ", ".join(missing))
        return normalized_aoi(gpd.read_file(path))


def aoi_map(tile_url=None):
    m = folium.Map(location=[30, 0], zoom_start=2, tiles="OpenStreetMap")
    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
        attr="Tiles © Esri", name="Topographic", overlay=False,
    ).add_to(m)
    if tile_url:
        folium.TileLayer(
            tiles=tile_url, attr="GFPLAIN250 / Google Earth Engine",
            name="Global floodplain (250 m)", overlay=True, opacity=0.45,
        ).add_to(m)
    Draw(
        export=False,
        draw_options={
            "polyline": False, "polygon": {"allowIntersection": False},
            "rectangle": True, "circle": False, "circlemarker": False, "marker": False,
        },
    ).add_to(m)
    folium.LayerControl().add_to(m)
    return m


def floodplain_preview(project):
    with ee_lock():
        initialize_ee(project)
        fp = ee.ImageCollection(GFP_COLLECTION).mosaic().remap([0], [1])
        return fp.getMapId({"min": 1, "max": 1, "palette": ["002B4D"]})["tile_fetcher"].url_format


def download_file(url, destination):
    """Stream large remote files to disk rather than keeping them in RAM."""
    if not url.lower().startswith(("https://", "http://")):
        raise ValueError("The dataset download link is not an HTTP(S) URL.")
    with requests.get(url, stream=True, timeout=(30, 300)) as response:
        response.raise_for_status()
        with Path(destination).open("wb") as file:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    file.write(chunk)
    return Path(destination)


def extract_member(archive, target, suffix, preferred_name=None):
    """Extract one data file without blindly extracting archive paths."""
    with zipfile.ZipFile(archive) as z:
        members = [
            m for m in z.infolist()
            if not m.is_dir() and m.filename.lower().endswith(suffix.lower())
        ]
        if preferred_name:
            match = [m for m in members if Path(m.filename).name.lower() == preferred_name.lower()]
            if match:
                members = match
        if len(members) != 1:
            raise ValueError(f"Expected one {suffix} file in {Path(archive).name}; found {len(members)}.")
        with z.open(members[0]) as src, Path(target).open("wb") as dst:
            shutil.copyfileobj(src, dst)
    return Path(target)


FP_HINTS = {
    "FP-201": "The GFPLAIN250 collection is inaccessible or missing, or the service account cannot compute pixels.",
    "FP-202": "Earth Engine rejected the request size or computation limits. Try a smaller boundary.",
    "FP-203": "Earth Engine quota or rate limit reached. Check project quotas.",
    "FP-204": "Earth Engine could not compute GFPLAIN250 pixels. Check asset access or service health.",
    "FP-205": "Earth Engine returned a pixel array with an unexpected shape or band.",
    "FP-206": "The local floodplain raster could not be saved. Check server storage and resources.",
    "FP-207": "The study geometry could not be prepared for Earth Engine.",
    "FP-208": "Earth Engine rejected the pixel-grid coordinate reference system.",
}


class FloodplainExtractionError(RuntimeError):
    def __init__(self, code):
        self.code = code
        message = (
            "Earth Engine could not complete the floodplain extraction. "
            "Please try a smaller boundary or contact the app administrator. "
            f"Reference: {code}."
        )
        super().__init__(message)


class FloodplainProjectionError(RuntimeError):
    """Internal signal to retry a rejected CRS on a geographic download grid."""


def is_projection_error(exc):
    msg = str(exc).lower()
    return (
        any(token in msg for token in ("could not parse", "cannot parse", "unable to parse", "failed to parse", "invalid", "not supported", "unsupported", "unrecognized", "not recognized", "unknown"))
        and any(token in msg for token in ("epsg:", "projection", "crs", "projcs", "projcrs", "wkt", "coordinate reference system"))
    )


def sanitized_provider_detail(exc):
    """Owner-only diagnostics; strip credential-like data and URL material."""
    value = str(exc)
    try:
        info = service_account_info() or {}
        for name in ("private_key", "private_key_id", "client_email", "client_id"):
            secret = info.get(name)
            if isinstance(secret, str) and secret:
                value = value.replace(secret, "[REDACTED]")
                value = value.replace(json.dumps(secret)[1:-1], "[REDACTED]")
    except Exception:
        pass
    value = re.sub(r"-----BEGIN [^-]+-----[\s\S]*?-----END [^-]+-----", "[REDACTED KEY]", value)
    value = re.sub(r"https?://[^\s\"']+", "[REDACTED URL]", value)
    value = re.sub(r"(?i)bearer\s+[^\s,;]+", "Bearer [REDACTED]", value)
    value = re.sub(r"(?i)(access_token|refresh_token|id_token|api_key|private_key|client_secret|authorization)([\"']?\s*[:=]\s*)[^\s,;]+", r"\1\2[REDACTED]", value)
    value = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED EMAIL]", value)
    value = re.sub(r"\s+", " ", value).strip()
    # This is emitted only to the Streamlit server console, never to visitors.
    return f"{type(exc).__name__}: {value[:800]}"


def log_floodplain_provider_error(stage, exc):
    EE_LOG.warning("Floodplain provider diagnostic (%s): %s", stage, sanitized_provider_detail(exc))


def fail_floodplain(code):
    EE_LOG.warning("Floodplain extraction failed [%s]. %s", code, FP_HINTS[code])
    raise FloodplainExtractionError(code) from None


def classify_floodplain_error(exc):
    message = str(exc).lower()  # Inspect privately; never log raw provider details.
    if any(p in message for p in (
        "quota", "rate limit", "resource_exhausted", "too many requests", "429"
    )):
        return "FP-203"
    if any(p in message for p in (
        "too many pixels", "request size", "maximum grid", "too large",
        "memory limit", "computation timed out", "computation is too large"
    )):
        return "FP-202"
    if any(p in message for p in (
        "permission", "forbidden", "not found", "access denied", "asset not",
        "no bands", "empty image", "403", "404"
    )):
        return "FP-201"
    return "FP-204"


def _decode_floodplain_numpy(pixels, height, width):
    if not isinstance(pixels, np.ndarray) or not pixels.dtype.names or "Floodplain" not in pixels.dtype.names:
        raise ValueError("Expected a structured NumPy array with a Floodplain band.")
    raw = np.asarray(pixels["Floodplain"])
    if raw.shape != (height, width):
        raise ValueError("Returned array does not match the requested grid dimensions.")
    return raw


def _decode_floodplain_geotiff(payload, grid):
    if not isinstance(payload, (bytes, bytearray)):
        raise ValueError("Expected GeoTIFF binary data.")
    with rasterio.MemoryFile(bytes(payload)) as mem:
        with mem.open() as src:
            if src.count != 1 or src.width != grid["width"] or src.height != grid["height"]:
                raise ValueError("Returned GeoTIFF does not match the requested raster dimensions.")
            # When present, verify the provider's spatial metadata against the known grid.
            # If omitted, the explicit computePixels grid determines the pixel locations.
            if src.crs is not None and (
                src.crs != grid["crs"] or not src.transform.almost_equals(grid["transform"], precision=0.0001)
            ):
                raise ValueError("Returned GeoTIFF does not match the requested projection/transform.")
            return src.read(1, masked=True).filled(0)


def _diagnose_floodplain_source(region, request):
    """Only run two tiny owner-facing diagnostics after an unclassified failure."""
    try:
        probe = ee.Image.constant(1).rename("probe").toUint8()
        tiny_grid = dict(request["grid"])
        tiny_grid["dimensions"] = {"width": 1, "height": 1}
        ee.data.computePixels({
            "expression": probe, "fileFormat": "GEO_TIFF", "bandIds": ["probe"],
            "grid": tiny_grid,
        })
        EE_LOG.warning("Floodplain provider diagnostic: authenticated one-pixel compute succeeded.")
    except Exception as exc:
        log_floodplain_provider_error("one-pixel compute", exc)
    try:
        count = ee.ImageCollection(GFP_COLLECTION).filterBounds(region).size().getInfo()
        if isinstance(count, (int, float)):
            EE_LOG.warning("Floodplain provider diagnostic: %d GFPLAIN250 images intersect the requested study area.", int(count))
    except Exception as exc:
        log_floodplain_provider_error("GFPLAIN250 source availability", exc)


def fetch_floodplain_pixels(request, grid, region, allow_projection_fallback=False):
    """Try NumPy encoding, then GeoTIFF encoding on the identical authorized grid."""
    try:
        pixels = ee.data.computePixels({**request, "fileFormat": "NUMPY_NDARRAY"})
    except Exception as exc:
        log_floodplain_provider_error("NumPy computePixels request", exc)
        if is_projection_error(exc):
            if allow_projection_fallback:
                raise FloodplainProjectionError() from None
            fail_floodplain("FP-208")
        code = classify_floodplain_error(exc)
        # Avoid redundant expensive requests on known quota, permission or size failures.
        if code != "FP-204":
            fail_floodplain(code)
    else:
        try:
            return _decode_floodplain_numpy(pixels, grid["height"], grid["width"])
        except Exception as exc:
            log_floodplain_provider_error("NumPy response decoding", exc)

    try:
        payload = ee.data.computePixels({**request, "fileFormat": "GEO_TIFF"})
    except Exception as exc:
        log_floodplain_provider_error("GeoTIFF computePixels retry", exc)
        if is_projection_error(exc):
            if allow_projection_fallback:
                raise FloodplainProjectionError() from None
            fail_floodplain("FP-208")
        code = classify_floodplain_error(exc)
        if code == "FP-204":
            _diagnose_floodplain_source(region, request)
        fail_floodplain(code)
    try:
        raw = _decode_floodplain_geotiff(payload, grid)
    except Exception as exc:
        log_floodplain_provider_error("GeoTIFF response decoding", exc)
        fail_floodplain("FP-205")
    EE_LOG.info("Floodplain pixels retrieved with authenticated GeoTIFF fallback.")
    return raw


def ee_grid_definition(grid, *, explicit_wkt=False):
    """Convert a raster grid to the Earth Engine PixelGrid REST schema."""
    t = grid["transform"]
    crs = grid["crs"]
    definition = {
        "dimensions": {"width": grid["width"], "height": grid["height"]},
        "affineTransform": {
            "scaleX": t.a, "shearX": t.b, "translateX": t.c,
            "shearY": t.d, "scaleY": t.e, "translateY": t.f,
        },
    }
    # The deployed EE service rejected the EPSG:6933 identifier even for a
    # constant one-pixel image. Supply its full, equivalent WKT1 definition.
    if explicit_wkt:
        definition["crsWkt"] = crs.to_wkt(version="WKT1_GDAL")
    else:
        definition["crsCode"] = crs.to_string()
    return definition


def geographic_download_grid(grid):
    """Build a WGS84 grid that covers the entire equal-area target."""
    t = grid["transform"]
    bounds = rasterio.transform.array_bounds(grid["height"], grid["width"], t)
    west, south, east, north = transform_bounds(grid["crs"], "EPSG:4326", *bounds)
    # A 0.0019 degree step is at most ~250 m in either EPSG:6933 axis.
    # Include one extra cell of source coverage on each edge, then restore
    # the exact 250 m final grid locally using nearest-neighbor resampling.
    step = GRID_SCALE / 130_000.0
    left = max(-180.0, west - step)
    top = min(90.0, north + step)
    right = min(180.0, east + step)
    bottom = max(-90.0, south - step)
    width = max(1, int(np.ceil((right - left) / step)))
    height = max(1, int(np.ceil((top - bottom) / step)))
    if width > 9_900 or height > 9_900 or width * height > 25_000_000:
        fail_floodplain("FP-202")
    return {
        "crs": rasterio.crs.CRS.from_epsg(4326),
        "transform": rasterio.transform.from_bounds(left, bottom, right, top, width, height),
        "width": width,
        "height": height,
    }


def export_floodplain(aoi, project, out_path):
    """Request GFPLAIN250 pixels directly through authenticated Earth Engine."""
    # Construct an explicit pixel-aligned 250 m equal-area grid.
    # A single UInt8 band at this limit is safely below the computePixels
    # request limit (48 MB uncompressed). No unauthenticated download URL.
    projected = aoi.to_crs(GRID_CRS)
    xmin, ymin, xmax, ymax = projected.total_bounds
    left = float(np.floor(xmin / GRID_SCALE) * GRID_SCALE)
    right = float(np.ceil(xmax / GRID_SCALE) * GRID_SCALE)
    bottom = float(np.floor(ymin / GRID_SCALE) * GRID_SCALE)
    top = float(np.ceil(ymax / GRID_SCALE) * GRID_SCALE)
    width = max(1, int(round((right - left) / GRID_SCALE)))
    height = max(1, int(round((top - bottom) / GRID_SCALE)))
    if width > 9_900 or height > 9_900 or width * height > 25_000_000:
        raise ValueError("The boundary is too large for a single Earth Engine export. Select a smaller area.")

    transform = rasterio.transform.from_origin(left, top, GRID_SCALE, GRID_SCALE)
    grid = {
        "crs": rasterio.crs.CRS.from_string(GRID_CRS),
        "transform": transform,
        "width": width,
        "height": height,
    }
    geom = aoi.geometry.iloc[0]
    with ee_lock():
        initialize_ee(project)
        try:
            region = ee.Geometry(
                json.loads(json.dumps(mapping(geom))),
                proj="EPSG:4326", geodesic=False,
            )
        except Exception as exc:
            log_floodplain_provider_error("prepare study geometry", exc)
            fail_floodplain("FP-207")
        try:
            # Preserve the notebook's original GFPLAIN250 mask (raw 0 -> 1).
            floodplain = (
                ee.ImageCollection(GFP_COLLECTION)
                .filterBounds(region).mosaic().select([0]).clip(region)
                .remap([0], [1]).rename("Floodplain")
                .unmask(0, sameFootprint=False).clip(region).toUint8()
            )
        except Exception as exc:
            log_floodplain_provider_error("build GFPLAIN250 expression", exc)
            fail_floodplain(classify_floodplain_error(exc))

        request = {
            "expression": floodplain,
            "bandIds": ["Floodplain"],
            "grid": ee_grid_definition(grid, explicit_wkt=True),
        }
        try:
            raw = fetch_floodplain_pixels(request, grid, region, allow_projection_fallback=True)
        except FloodplainProjectionError:
            EE_LOG.warning("Earth Engine rejected the equal-area projection; retrying with EPSG:4326 and local 250 m reprojection.")
            source_grid = geographic_download_grid(grid)
            source_request = {**request, "grid": ee_grid_definition(source_grid)}
            # Download the same categorical mask in a supported CRS.
            source = fetch_floodplain_pixels(source_request, source_grid, region)
            try:
                raw = np.zeros((height, width), dtype="uint8")
                reproject(
                    source=np.asarray(source, dtype="uint8"), destination=raw,
                    src_transform=source_grid["transform"], src_crs=source_grid["crs"],
                    dst_transform=transform, dst_crs=grid["crs"], dst_nodata=0,
                    resampling=Resampling.nearest,
                )
            except Exception as exc:
                log_floodplain_provider_error("local geographic raster reprojection", exc)
                fail_floodplain("FP-205")

    try:
        inside = geometry_mask(
            [mapping(projected.geometry.iloc[0])], transform=transform,
            out_shape=(height, width), invert=True,
        )
        flood = ((raw == 1) & inside).astype("uint8")
    except FloodplainExtractionError:
        raise
    except Exception:
        fail_floodplain("FP-205")
    if not flood.any():
        raise ValueError("No GFPLAIN250 floodplain pixels were found in the selected boundary.")
    try:
        write_raster(out_path, flood, grid, nodata=0)
    except Exception:
        fail_floodplain("FP-206")
    return flood, grid


def download_usgs_pair(years, work):
    archive = work / "USGS_lookup_table.zip"
    output = gdown.download(USGS_LOOKUP, str(archive), fuzzy=True, quiet=True)
    if not output or not archive.exists():
        raise RuntimeError("Could not download the USGS lookup table from the original Google Drive link.")
    table_path = extract_member(archive, work / "lookup.csv", ".csv", "USGS_lookup_table.csv")
    table = pd.read_csv(table_path)
    if not {"Year", "Link"}.issubset(table.columns):
        raise ValueError("The USGS lookup table must contain Year and Link columns.")
    paths = []
    for year in years:
        rows = table.loc[pd.to_numeric(table["Year"], errors="coerce").eq(year), "Link"].dropna()
        if rows.empty:
            raise ValueError(f"Year {year} has no entry in the original USGS lookup table.")
        paths.append(download_file(str(rows.iloc[0]), work / f"USGS_{year}.tif"))
    return paths


def download_nlcd(year, work):
    # Both dates must use categorical land-cover products, not fractional imperviousness.
    name = f"Annual_NLCD_LndCov_{year}_CU_C1V2"
    archive = download_file(NLCD_BASE + name + ".zip", work / f"{name}.zip")
    return extract_member(archive, work / f"{name}.tif", ".tif", name + ".tif")


def download_esa(year, work, aoi):
    version = "v2_0_7cds" if year < 2016 else "v2_1_1"
    archive = work / f"ESA_{year}.zip"
    key = setting("CDS_KEY")
    kwargs = {"url": setting("CDS_URL", CDS_URL), "key": key} if key else {}
    client = cdsapi.Client(**kwargs)
    client.retrieve(
        "satellite-land-cover",
        {"variable": "all", "year": [str(year)], "version": [version]},
        str(archive),
    )
    nc = work / f"ESA_{year}.nc"
    preferred = (
        f"ESACCI-LC-L4-LCCS-Map-300m-P1Y-{year}-v2.0.7cds.nc" if year < 2016
        else f"C3S-LC-L4-LCCS-Map-300m-P1Y-{year}-v2.1.1.nc"
    )
    if zipfile.is_zipfile(archive):
        extract_member(archive, nc, ".nc", preferred)
    else:
        # Some CDS responses may contain a direct NetCDF file.
        archive.rename(nc)
    west, south, east, north = aoi.total_bounds
    output = work / f"ESA_{year}.tif"
    with xr.open_dataset(nc, mask_and_scale=False) as ds:
        data = ds["lccs_class"].squeeze(drop=True)
        if "lat" not in data.dims or "lon" not in data.dims:
            raise ValueError("The ESA NetCDF file does not have expected lat/lon coordinates.")
        # Include partial edge pixels; then normalize spatial axis directions.
        data = data.sortby("lat", ascending=False).sortby("lon")
        data = data.sel(lat=slice(north + 0.02, south - 0.02), lon=slice(west - 0.02, east + 0.02))
        if data.sizes["lat"] < 2 or data.sizes["lon"] < 2:
            raise ValueError("ESA data could not be subset for this study boundary.")
        data = data.rio.set_spatial_dims(x_dim="lon", y_dim="lat").rio.write_crs("EPSG:4326")
        data.rio.to_raster(output)
    return output


def reclassify(raw, source):
    result = np.zeros(raw.shape, dtype=np.uint8)
    for old, new in RECLASS[source].items():
        result[raw == old] = new
    return result


def align_landcover(path, grid, flood, source):
    """Resample categorical data using nearest-neighbor, then reclassify and mask."""
    raw = np.zeros(flood.shape, dtype=np.int32)
    with rasterio.open(path) as src:
        if src.crs is None:
            raise ValueError(f"{Path(path).name} has no CRS.")
        reproject(
            source=rasterio.band(src, 1), destination=raw,
            src_transform=src.transform, src_crs=src.crs, src_nodata=src.nodata,
            dst_transform=grid["transform"], dst_crs=grid["crs"],
            dst_nodata=0, resampling=Resampling.nearest,
        )
    result = reclassify(raw, source)
    result[flood != 1] = 0
    return result


def change_map(initial, final, flood, increases_only=False):
    """Return 2=change, 1=no change, 255=outside/unknown."""
    comparable = (flood == 1) & (initial > 0) & (final > 0)
    changed = (final > initial) if increases_only else (final != initial)
    out = np.full(flood.shape, NODATA_CHANGE, dtype=np.uint8)
    out[comparable] = 1
    out[comparable & changed] = 2
    return out, comparable


def write_raster(path, data, grid, nodata):
    # Build a clean profile so source-specific TIFF tags cannot carry through.
    with rasterio.open(
        path, "w", driver="GTiff", height=data.shape[0], width=data.shape[1],
        count=1, dtype="uint8", crs=grid["crs"], transform=grid["transform"],
        nodata=nodata, compress="deflate",
    ) as dst:
        dst.write(data.astype(np.uint8), 1)


def polygonize_value(array, value, grid):
    selected = array == value
    features = [
        {"geometry": geometry, "properties": {"raster_val": int(code)}}
        for geometry, code in shapes(array, mask=selected, transform=grid["transform"])
    ]
    if not features:
        return gpd.GeoDataFrame({"raster_val": []}, geometry=[], crs=grid["crs"])
    return gpd.GeoDataFrame.from_features(features, crs=grid["crs"])


def area_stats(flood, change, comparable, grid):
    # The analysis grid uses a meter-based equal-area CRS. Account for the actual affine.
    tr = grid["transform"]
    cell_km2 = abs(tr.a * tr.e - tr.b * tr.d) / 1_000_000
    area = np.count_nonzero(flood == 1) * cell_km2
    changed = np.count_nonzero(change == 2) * cell_km2
    covered = np.count_nonzero(comparable) * cell_km2
    return {
        "floodplain_km2": float(area), "change_km2": float(changed),
        "comparable_km2": float(covered),
        "change_pct_floodplain": float(100 * changed / area) if area else 0.0,
        "change_pct_comparable": float(100 * changed / covered) if covered else 0.0,
        "coverage_pct": float(100 * covered / area) if area else 0.0,
    }


def make_result_map(aoi, fp_gdf, changed_gdf, stats, start, end, source, mode):
    west, south, east, north = aoi.total_bounds
    m = folium.Map(
        location=[(north + south) / 2, (east + west) / 2],
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}",
        attr="Tiles © Esri", zoom_start=8,
    )
    folium.GeoJson(aoi.to_json(), name="Study boundary", style_function=lambda _: {
        "color": "#222222", "weight": 2, "fillOpacity": 0,
    }).add_to(m)
    folium.GeoJson(fp_gdf.to_crs("EPSG:4326").to_json(), name="Floodplain", style_function=lambda _: {
        "color": "#2563eb", "weight": 0.5, "fillColor": "#2563eb", "fillOpacity": 0.30,
    }).add_to(m)
    if not changed_gdf.empty:
        folium.GeoJson(changed_gdf.to_crs("EPSG:4326").to_json(), name="Land-use change", style_function=lambda _: {
            "color": "#dc2626", "weight": 0.6, "fillColor": "#dc2626", "fillOpacity": 0.8,
        }).add_to(m)
    m.fit_bounds([[south, west], [north, east]])
    legend = f"""
    <div style="position:fixed;bottom:32px;left:16px;z-index:9999;background:white;
    color:#111827;padding:12px;border:1px solid #cbd5e1;border-radius:8px;font-size:13px;">
    <b>{source} · {start}–{end}</b><br>{mode}<br>
    <span style="color:#2563eb;">■</span> Floodplain<br>
    <span style="color:#dc2626;">■</span> Land-use change<br>
    <hr style="margin:6px 0">
    Floodplain: {stats['floodplain_km2']:,.2f} km²<br>
    Change: {stats['change_km2']:,.2f} km² ({stats['change_pct_floodplain']:.2f}%)<br>
    Comparable coverage: {stats['coverage_pct']:.2f}%
    </div>"""
    m.get_root().html.add_child(folium.Element(legend))
    folium.LayerControl().add_to(m)
    return m


def analyze(aoi, source, start, end, project, project_name, increases_only, report):
    """Run one isolated analysis and return only the deliverable/result data."""
    if start >= end:
        raise ValueError("The final year must be after the initial year.")
    mode = "Positive class difference only" if increases_only else "Any land-cover class change"
    with tempfile.TemporaryDirectory(prefix="fpluc_") as temp:
        work = Path(temp)
        output = work / f"FPLUC_results_{project_name}"
        output.mkdir()
        report("Extracting global floodplain from Earth Engine…")
        flood, grid = export_floodplain(aoi, project, output / "floodplain.tif")
        report("Floodplain extracted. Preparing the study-area and floodplain GIS layers…")
        aoi.to_file(output / "boundary_GCS.shp", index=False)
        fp_gdf = polygonize_value(flood, 1, grid)
        fp_gdf.to_file(output / "floodplain.shp", index=False)

        if source == "USGS":
            report("Downloading original USGS land-cover rasters…")
            initial_path, final_path = download_usgs_pair((start, end), work)
        else:
            download = download_nlcd if source == "NLCD" else lambda yr, folder: download_esa(yr, folder, aoi)
            report(f"Downloading {source} land cover for {start}…")
            initial_path = download(start, work)
            report(f"Downloading {source} land cover for {end}…")
            final_path = download(end, work)

        report("Aligning the land-cover rasters and detecting change…")
        initial = align_landcover(initial_path, grid, flood, source)
        final = align_landcover(final_path, grid, flood, source)
        change, comparable = change_map(initial, final, flood, increases_only)
        if not comparable.any():
            raise ValueError("No overlapping, recognized land-cover pixels exist within this floodplain for both dates.")
        write_raster(output / "landuse_initial.tif", initial, grid, 0)
        write_raster(output / "landuse_final.tif", final, grid, 0)
        write_raster(output / "Final_Map.tif", change, grid, NODATA_CHANGE)
        stats = area_stats(flood, change, comparable, grid)

        report("Creating GIS outputs, summary and interactive map…")
        changed_gdf = polygonize_value(change, 2, grid)
        if not changed_gdf.empty:
            changed_gdf.to_file(output / "Final_Map.shp", index=False)
        else:
            (output / "Final_Map.geojson").write_text(
                '{"type":"FeatureCollection","features":[]}', encoding="utf-8"
            )
        m = make_result_map(aoi, fp_gdf, changed_gdf, stats, start, end, source, mode)
        m.save(str(output / "CNC_Map.html"))
        summary = {
            "project": project_name, "source": source, "initial_year": start,
            "final_year": end, "change_detection": mode, "grid_crs": GRID_CRS,
            "nominal_resolution_m": GRID_SCALE, **stats,
        }
        pd.DataFrame([summary]).to_csv(output / "summary.csv", index=False)
        pd.DataFrame(CLASS_NAMES.items(), columns=["value", "land_cover_class"]).to_csv(
            output / "landcover_legend.csv", index=False
        )
        (output / "raster_codes.txt").write_text(
            "floodplain.tif: 1=floodplain, 0=outside/not mapped.\n"
            "landuse_initial.tif, landuse_final.tif: 1–7=land-cover classes; 0=nodata/outside.\n"
            "Final_Map.tif: 2=change, 1=comparable but not classified as change; 255=nodata/outside.\n"
            "Change percentages are reported for both total floodplain and comparable coverage.\n",
            encoding="utf-8",
        )
        archive = shutil.make_archive(str(output), "zip", root_dir=work, base_dir=output.name)
        return {
            "summary": summary, "map_html": (output / "CNC_Map.html").read_text(encoding="utf-8"),
            "archive": Path(archive).read_bytes(), "filename": Path(archive).name,
        }


def main():
    st.set_page_config(page_title="Floodplain Land Use Change", page_icon="🌊", layout="wide")
    st.title("Floodplain Land Use Change")
    st.markdown("Map land-cover change within floodplains using GFPLAIN250 and historical land-use datasets.")
    st.caption("Adapted from the Floodplain Land Use Change Python-Based Tool developed by Qianjin Zheng and Adnan Rajib, Hydrology and Hydroinformatics Innovation (H2I) Lab, University of Texas at Arlington.")

    project = configured_ee_project()
    service_configured = bool(project)
    if not service_configured:
        st.warning("The floodplain data service is temporarily unavailable. Please contact the app administrator. Reference: EE-101.")

    with st.sidebar:
        st.header("Project settings")
        name = st.text_input("Study name", value="MyStudy")
        source = st.selectbox("Land-use dataset", list(SOURCES), format_func=lambda s: {
            "USGS": "USGS · modeled historical land cover (CONUS)",
            "NLCD": "NLCD · annual land cover (CONUS)",
            "ESA": "ESA / C3S · global land cover",
        }[s])
        lower, upper = SOURCES[source]
        if source == "NLCD":
            st.caption("2025 requires the categorical land-cover archive to be available; the app does not substitute imperviousness.")
        if source == "ESA":
            st.caption("Global satellite land cover.")
        start = st.number_input("Initial year", min_value=lower, max_value=upper - 1,
                                value=lower, step=1, key=f"start_{source}")
        end = st.number_input("Final year", min_value=lower + 1, max_value=upper,
                              value=upper if source != "NLCD" else 2022, step=1, key=f"end_{source}")
        rule = st.radio(
            "Change detection",
            ["Any land-cover class change", "Positive class difference only (notebook rule)"],
            help="The recommended option detects all category transitions. The notebook subtracts numerical class codes and counts only increases.",
        )
        increases_only = rule.startswith("Positive")

    st.subheader("1. Study boundary")
    boundary_type = st.radio("Choose how to define your study area",
                             ["Draw on the map", "Upload a boundary"], horizontal=True)
    aoi = None
    if boundary_type == "Upload a boundary":
        uploads = st.file_uploader(
            "Upload a zipped shapefile, GeoJSON, or all shapefile components together",
            type=["zip", "geojson", "json", "shp", "dbf", "shx", "prj", "cpg", "fix", "qix", "sbn", "sbx", "xml"],
            accept_multiple_files=True,
        )
        if uploads:
            try:
                aoi = load_uploaded_aoi(uploads)
                st.success("Study area loaded successfully.")
            except Exception as exc:
                st.error(f"Unable to read boundary: {exc}")
    else:
        col_a, col_b = st.columns([3, 1], vertical_alignment="center")
        with col_a:
            st.caption("Zoom to your location, then draw a polygon or rectangle. The most recent drawing is used.")
        with col_b:
            if st.button("Show floodplains on map", disabled=not service_configured):
                try:
                    with st.spinner("Loading floodplains…"):
                        st.session_state["floodplain_preview"] = floodplain_preview(project)
                except EarthEngineConnectionError as exc:
                    st.error(str(exc))
                except Exception:
                    st.error("Floodplain preview is temporarily unavailable. Please try again later or contact the app administrator.")
        map_state = st_folium(
            aoi_map(st.session_state.get("floodplain_preview")),
            key="aoi_draw_map", height=510, use_container_width=True,
            returned_objects=["all_drawings", "last_active_drawing"],
        ) or {}
        drawings = map_state.get("all_drawings")
        if isinstance(drawings, list):
            if drawings:
                st.session_state["drawn_aoi"] = drawings[-1]
            else:
                st.session_state.pop("drawn_aoi", None)
        elif map_state.get("last_active_drawing"):
            st.session_state["drawn_aoi"] = map_state["last_active_drawing"]
        if st.session_state.get("drawn_aoi"):
            try:
                feature = st.session_state["drawn_aoi"]
                aoi = normalized_aoi(gpd.GeoDataFrame(
                    geometry=[shape(feature["geometry"])], crs="EPSG:4326"
                ))
                st.success("Study area is ready.")
            except Exception as exc:
                st.error(f"Invalid drawing: {exc}")

    if aoi is not None:
        west, south, east, north = aoi.total_bounds
        st.caption(f"Boundary extent: {west:.4f}°, {south:.4f}° to {east:.4f}°, {north:.4f}°")

    st.subheader("2. Run analysis")
    st.caption("Data downloads and processing may take several minutes or longer. For USGS and NLCD, select a study area in the conterminous United States.")
    if st.button("Run floodplain analysis", type="primary", disabled=aoi is None or not service_configured):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            st.error("Use 1–64 letters, numbers, underscores or hyphens for the project name.")
        elif start >= end:
            st.error("The final year must be after the initial year.")
        else:
            st.session_state.pop("analysis_result", None)
            with st.status("Running floodplain analysis…", expanded=True) as status:
                try:
                    result = analyze(aoi, source, int(start), int(end), project, name, increases_only, st.write)
                    st.session_state["analysis_result"] = result
                    status.update(label="Analysis complete", state="complete", expanded=False)
                except (EarthEngineConnectionError, FloodplainExtractionError, ValueError) as exc:
                    status.update(label="Analysis could not finish", state="error")
                    st.error(str(exc))
                except Exception:
                    status.update(label="Analysis could not finish", state="error")
                    # Don't expose tokens or signed download URLs in exception text.
                    st.error("A data service could not complete the analysis. Try again with a smaller study area or different available years, or contact the app administrator.")

    result = st.session_state.get("analysis_result")
    if result:
        s = result["summary"]
        st.subheader("3. Analysis results")
        st.caption(f"{s['project']} · {s['source']} · {s['initial_year']}–{s['final_year']} · {s['change_detection']}")
        a, b, c = st.columns(3)
        a.metric("Floodplain area", f"{s['floodplain_km2']:,.2f} km²")
        b.metric("Detected change", f"{s['change_km2']:,.2f} km²")
        c.metric("Change / floodplain", f"{s['change_pct_floodplain']:.2f}%")
        st.caption(f"Comparable land-cover coverage: {s['coverage_pct']:.2f}% of floodplain. "
                   f"Change / comparable area: {s['change_pct_comparable']:.2f}%.")
        if s["coverage_pct"] < 99.99:
            st.warning("Some floodplain pixels have missing or unrecognized land-cover data. "
                       "Review comparable coverage when interpreting the percentages.")
        if s["change_km2"] == 0:
            st.info("No change was detected by the selected rule among comparable pixels.")
        st.components.v1.html(result["map_html"], height=570, scrolling=False)
        st.download_button("Download all GIS results (.zip)", result["archive"],
                           file_name=result["filename"], mime="application/zip", type="primary")

    with st.expander("Data sources and methodology"):
        st.markdown("""
- **GFPLAIN250m** — Nardi et al. (2019), [Scientific Data](https://doi.org/10.1038/sdata.2018.309).
- **USGS** — Sohl et al. (2018), [Modeled historical land cover](https://doi.org/10.5066/F7KK99RR), [Land-cover projections](https://doi.org/10.5066/P95AK9HP).
- **NLCD** — [Annual NLCD data](https://www.mrlc.gov/); Homer et al. (2020), [land-cover change patterns](https://doi.org/10.1016/j.isprsjprs.2020.02.019).
- **ESA / C3S** — [Copernicus Climate Data Store](https://cds.climate.copernicus.eu/), satellite land cover.

The app applies the notebook's seven-class reclassification tables and a common 250 m equal-area grid (EPSG:6933). Nearest-neighbor resampling avoids creating fractional class codes. The default change rule compares all categories; the notebook's positive-difference rule remains selectable. Results are grid-based estimates, not ground-verified floodplain boundaries or damage estimates.
        """)


if __name__ == "__main__":
    main()
