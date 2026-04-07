"""
GIS tools for the OpenAI GIS Analyst bot.
Wraps LINZ WFS, Nominatim geocoding, and Leaflet map rendering.
"""
import json
import os
import time
import uuid
from pathlib import Path

import folium
import geopandas as gpd
import requests
from pyproj import Transformer
from shapely.geometry import Point

LINZ_API_KEY = os.environ.get("LINZ_WFS_KEY", "")
NIWA_API_KEY = os.environ.get("NIWA_API_KEY", "")
MAPS_DIR = Path(__file__).parent / "maps"
MAPS_DIR.mkdir(exist_ok=True)

# In-memory GeoJSON cache — keyed by short UUID, cleared on restart
_geojson_cache: dict[str, str] = {}

# Base URL for serving rendered maps (set via MAP_BASE_URL env var)
MAP_BASE_URL = os.environ.get("MAP_BASE_URL", "http://localhost:8095")

KNOWN_LAYERS = [
    {"id": "122657", "name": "NZ Property Boundaries",    "description": "Parcel polygons for all NZ properties"},
    {"id": "50804",  "name": "NZ Primary Land Parcels",   "description": "Primary land title parcels"},
    {"id": "51572",  "name": "NZ Street Address",         "description": "Authoritative street addresses"},
    {"id": "101292", "name": "NZ Road Centrelines",       "description": "Road network centrelines"},
    {"id": "50329",  "name": "NZ Coastlines and Islands", "description": "Coastline and island polygons"},
    {"id": "50308",  "name": "NZ Lake Polygons",          "description": "Lake boundaries"},
    {"id": "50353",  "name": "NZ River Polygons",         "description": "River body polygons"},
    {"id": "51571",  "name": "NZ Suburbs and Localities", "description": "Suburb and locality boundaries"},
    {"id": "50169",  "name": "NZ Building Outlines",      "description": "Building footprint polygons"},
]


def list_linz_layers() -> str:
    """Return the list of commonly used LINZ WFS layers."""
    lines = ["Available LINZ layers:\n"]
    for l in KNOWN_LAYERS:
        lines.append(f"  [{l['id']}] {l['name']} — {l['description']}")
    return "\n".join(lines)


def geocode_address(address: str) -> str:
    """Geocode a NZ address using Nominatim. Returns lat/lon and display name."""
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": address, "format": "json", "limit": 1, "countrycodes": "nz"},
            headers={"User-Agent": "openai-gis-analyst/1.0"},
            timeout=15,
        )
        r.raise_for_status()
        results = r.json()
        if not results:
            return f"Error: no geocoding results found for '{address}'. Try adding 'New Zealand' or more context."
        hit = results[0]
        return json.dumps({
            "lat": float(hit["lat"]),
            "lon": float(hit["lon"]),
            "display_name": hit["display_name"],
            "type": hit.get("type", ""),
        })
    except Exception as e:
        return f"Error: geocoding failed — {e}"


def fetch_parcels(address: str, buffer_m: int = 1000, layer_id: str = "122657") -> str:
    """
    Fetch LINZ WFS features clipped to a buffer around a geocoded address.
    Returns GeoJSON string + stats. CRS: EPSG:2193 (NZTM).
    """
    if not LINZ_API_KEY:
        return "Error: LINZ_WFS_KEY not configured on this server."

    # Geocode
    geo_result = json.loads(geocode_address(address))
    if "Error" in str(geo_result):
        return str(geo_result)

    lat, lon = geo_result["lat"], geo_result["lon"]

    # WGS84 → EPSG:2193
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:2193", always_xy=True)
    x, y = transformer.transform(lon, lat)

    # Bounding box
    buf = int(buffer_m)
    bbox_str = f"{x-buf},{y-buf},{x+buf},{y+buf}"

    layer = f"layer-{layer_id}"
    typename = f"data.linz.govt.nz:{layer}"
    wfs_url = f"https://data.linz.govt.nz/services;key={LINZ_API_KEY}/wfs/{layer}/"

    try:
        r = requests.get(wfs_url, params={
            "service": "WFS", "version": "2.0.0", "request": "GetFeature",
            "typeNames": typename, "outputFormat": "application/json",
            "srsName": "EPSG:2193", "bbox": f"{bbox_str},EPSG:2193", "count": 5000,
        }, timeout=60)
        r.raise_for_status()
    except Exception as e:
        # Scrub API key from error before returning to LLM context
        safe = str(e).replace(LINZ_API_KEY, "[redacted]") if LINZ_API_KEY else str(e)
        return f"Error: LINZ WFS request failed — {safe}"

    try:
        gdf = gpd.GeoDataFrame.from_features(r.json()["features"], crs="EPSG:2193")
    except Exception as e:
        safe = str(e).replace(LINZ_API_KEY, "[redacted]") if LINZ_API_KEY else str(e)
        return f"Error: could not parse WFS response — {safe}"

    if gdf.empty:
        return f"No features returned for '{address}' within {buffer_m}m. Check layer ID or try a larger buffer."

    # Clip to circular buffer
    centre = Point(x, y)
    gdf = gdf[gdf.geometry.intersects(centre.buffer(buf))].copy()

    # Fix invalid geometries
    invalid = (~gdf.geometry.is_valid).sum()
    if invalid:
        gdf["geometry"] = gdf.geometry.buffer(0)

    # Convert to WGS84 for GeoJSON output
    gdf_wgs = gdf.to_crs("EPSG:4326")
    gdf_wgs["geometry"] = gdf_wgs.geometry.simplify(0.00001, preserve_topology=True)

    geojson_str = gdf_wgs.to_json()
    layer_info = next((l for l in KNOWN_LAYERS if l["id"] == layer_id), {"name": f"Layer {layer_id}"})

    # Cache GeoJSON — pass compact summary to model, key for render_map
    cache_key = str(uuid.uuid4())[:8]
    _geojson_cache[cache_key] = geojson_str

    return json.dumps({
        "layer": layer_info["name"],
        "address": geo_result["display_name"],
        "centre_lat": lat,
        "centre_lon": lon,
        "buffer_m": buf,
        "feature_count": len(gdf),
        "columns": [c for c in gdf.columns if c != "geometry"][:10],
        "geojson_key": cache_key,  # use this key in render_map instead of the raw GeoJSON
    })


def render_map(geojson: str, centre_lat: float, centre_lon: float,
               title: str = "GIS Map", buffer_m: int = 1000,
               geojson_key: str = None) -> str:
    """
    Render a Leaflet HTML map from a GeoJSON string.
    Returns a URL to the hosted map file.
    """
    try:
        import json as _json
        # Resolve GeoJSON from cache key if provided
        if geojson_key and geojson_key in _geojson_cache:
            geojson = _geojson_cache[geojson_key]
        elif not geojson:
            return "Error: no GeoJSON provided — pass geojson_key from fetch_parcels result"
        gdf = gpd.GeoDataFrame.from_features(
            _json.loads(geojson)["features"], crs="EPSG:4326"
        )

        m = folium.Map(location=[centre_lat, centre_lon], zoom_start=15, tiles="CartoDB positron")

        # Feature polygons
        tooltip_fields = [c for c in gdf.columns if c != "geometry"][:5]
        folium.GeoJson(
            gdf.__geo_interface__,
            name=title,
            style_function=lambda _: {
                "fillColor": "#1d3a5c", "color": "#c89632",
                "weight": 1.5, "fillOpacity": 0.2,
            },
            highlight_function=lambda _: {
                "fillColor": "#c89632", "color": "#c89632",
                "weight": 2.5, "fillOpacity": 0.5,
            },
            tooltip=folium.GeoJsonTooltip(
                fields=tooltip_fields, aliases=tooltip_fields, localize=True
            ) if tooltip_fields else None,
        ).add_to(m)

        # Centre marker
        folium.Marker(
            location=[centre_lat, centre_lon],
            popup=title,
            icon=folium.Icon(color="red", icon="map-marker"),
        ).add_to(m)

        # Buffer circle
        folium.Circle(
            location=[centre_lat, centre_lon], radius=buffer_m,
            color="#c89632", weight=1.5, fill=False, dash_array="6",
            tooltip=f"{buffer_m}m search boundary",
        ).add_to(m)

        folium.LayerControl().add_to(m)

        # Always overwrite current map — single-user, no concurrency
        out_path = MAPS_DIR / "current.html"
        m.save(str(out_path))

        return json.dumps({
            "viewer_url": "viewer",
            "features_rendered": len(gdf),
            "title": title,
        })
    except Exception as e:
        return f"Error: map rendering failed — {e}"


# ---------------------------------------------------------------------------
# Freshwater Fish Data Tools
# ---------------------------------------------------------------------------

GBIF_NZFFD_KEY = "1cc1bd52-369e-4e54-b351-e7beacfda698"

# NZ native freshwater fish — common name → scientific name mapping
NZ_FISH_SPECIES = {
    "longfin eel": "Anguilla dieffenbachii",
    "shortfin eel": "Anguilla australis",
    "inanga": "Galaxias maculatus",
    "banded kokopu": "Galaxias fasciatus",
    "giant kokopu": "Galaxias argenteus",
    "shortjaw kokopu": "Galaxias postvectis",
    "koaro": "Galaxias brevipinnis",
    "common bully": "Gobiomorphus cotidianus",
    "upland bully": "Gobiomorphus breviceps",
    "redfin bully": "Gobiomorphus huttoni",
    "bluegill bully": "Gobiomorphus hubbsi",
    "giant bully": "Gobiomorphus gobioides",
    "common smelt": "Retropinna retropinna",
    "torrentfish": "Cheimarrichthys fosteri",
    "brown trout": "Salmo trutta",
    "rainbow trout": "Oncorhynchus mykiss",
    "canterbury galaxias": "Galaxias vulgaris",
    "alpine galaxias": "Galaxias paucispondylus",
    "lowland longjaw galaxias": "Galaxias cobitinis",
    "Canterbury mudfish": "Neochanna burrowsius",
    "brown mudfish": "Neochanna apoda",
    "black mudfish": "Neochanna diversus",
    "lamprey": "Geotria australis",
    "bluenose galaxias": "Galaxias cobitinis",
    "dwarf galaxias": "Galaxias divergens",
}


def search_fish_records(species: str = "", lat: float = None, lon: float = None,
                        radius_km: float = 10, limit: int = 50) -> str:
    """
    Search NZFFD fish occurrence records via GBIF API.
    Can filter by species (common or scientific name) and/or location.
    Returns observation records with coordinates, dates, and species info.
    """
    try:
        params = {
            "datasetKey": GBIF_NZFFD_KEY,
            "country": "NZ",
            "limit": min(int(limit), 300),
            "hasCoordinate": "true",
        }

        # Resolve common name to scientific name
        search_name = species.strip()
        if search_name.lower() in NZ_FISH_SPECIES:
            search_name = NZ_FISH_SPECIES[search_name.lower()]

        if search_name:
            params["scientificName"] = search_name

        if lat is not None and lon is not None:
            params["decimalLatitude"] = f"{float(lat) - float(radius_km)/111:.4f},{float(lat) + float(radius_km)/111:.4f}"
            params["decimalLongitude"] = f"{float(lon) - float(radius_km)/(111 * 0.7):.4f},{float(lon) + float(radius_km)/(111 * 0.7):.4f}"

        r = requests.get("https://api.gbif.org/v1/occurrence/search",
                         params=params, timeout=30)
        r.raise_for_status()
        data = r.json()

        records = []
        for occ in data.get("results", []):
            records.append({
                "species": occ.get("species", ""),
                "vernacularName": occ.get("vernacularName", ""),
                "lat": occ.get("decimalLatitude"),
                "lon": occ.get("decimalLongitude"),
                "date": occ.get("eventDate", ""),
                "locality": occ.get("locality", ""),
                "waterBody": occ.get("waterBody", ""),
                "recordedBy": occ.get("recordedBy", ""),
                "basisOfRecord": occ.get("basisOfRecord", ""),
                "gbifID": occ.get("gbifID", ""),
            })

        # Build GeoJSON for mapping
        features = []
        for rec in records:
            if rec["lat"] and rec["lon"]:
                features.append({
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [rec["lon"], rec["lat"]]},
                    "properties": {k: v for k, v in rec.items() if k not in ("lat", "lon")},
                })

        geojson_str = json.dumps({"type": "FeatureCollection", "features": features})
        cache_key = str(uuid.uuid4())[:8]
        _geojson_cache[cache_key] = geojson_str

        # Species summary
        species_counts = {}
        for rec in records:
            sp = rec["species"] or "Unknown"
            species_counts[sp] = species_counts.get(sp, 0) + 1

        return json.dumps({
            "total_records": data.get("count", 0),
            "returned": len(records),
            "species_summary": species_counts,
            "geojson_key": cache_key,
            "sample_records": records[:5],
            "source": "NIWA NZ Freshwater Fish Database (via GBIF)",
        })
    except Exception as e:
        return f"Error: GBIF search failed — {e}"


def search_fish_passage(lat: float, lon: float, radius_km: float = 5) -> str:
    """
    Search NIWA Fish Passage Assessment Tool (FPAT) for barriers near a location.
    Returns culverts, dams, weirs with fish passability scores.
    Requires NIWA_API_KEY environment variable.
    """
    if not NIWA_API_KEY:
        return json.dumps({
            "error": "NIWA API key not configured. Register free at https://developer.niwa.co.nz/get-started and set NIWA_API_KEY env var.",
            "status": "key_required",
        })

    try:
        # FPAT API uses NZTM coordinates
        transformer = Transformer.from_crs("EPSG:4326", "EPSG:2193", always_xy=True)
        x, y = transformer.transform(float(lon), float(lat))
        buf = float(radius_km) * 1000

        r = requests.get(
            "https://api.niwa.co.nz/fpat/v1/barriers",
            params={
                "minx": x - buf, "miny": y - buf,
                "maxx": x + buf, "maxy": y + buf,
            },
            headers={"x-apikey": NIWA_API_KEY},
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()

        barriers = data if isinstance(data, list) else data.get("features", data.get("barriers", []))

        # Build GeoJSON for mapping
        tf_back = Transformer.from_crs("EPSG:2193", "EPSG:4326", always_xy=True)
        features = []
        summary = {}
        for b in barriers:
            props = b.get("properties", b) if isinstance(b, dict) else {}
            btype = props.get("barrier_type", props.get("structure_type", "unknown"))
            summary[btype] = summary.get(btype, 0) + 1

            blon, blat = None, None
            if "geometry" in b and b["geometry"]:
                coords = b["geometry"].get("coordinates", [])
                if coords:
                    blon, blat = coords[0], coords[1]
            elif props.get("eastingNZTM") and props.get("northingNZTM"):
                blon, blat = tf_back.transform(float(props["eastingNZTM"]), float(props["northingNZTM"]))

            if blon and blat:
                features.append({
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [blon, blat]},
                    "properties": {
                        "type": btype,
                        "passability": props.get("passability", props.get("fish_passage_assessment", "")),
                        "name": props.get("name", props.get("stream_name", "")),
                    },
                })

        geojson_str = json.dumps({"type": "FeatureCollection", "features": features})
        cache_key = str(uuid.uuid4())[:8]
        _geojson_cache[cache_key] = geojson_str

        return json.dumps({
            "barrier_count": len(barriers),
            "type_summary": summary,
            "geojson_key": cache_key,
            "source": "NIWA Fish Passage Assessment Tool (FPAT)",
        })
    except Exception as e:
        safe = str(e).replace(NIWA_API_KEY, "[redacted]") if NIWA_API_KEY else str(e)
        return f"Error: FPAT search failed — {safe}"


def search_doc_fish_distributions(species: str = "") -> str:
    """
    Search DOC's non-migratory freshwater fish distribution dataset.
    Returns predicted distribution polygons for NZ native galaxiids and mudfish.
    """
    try:
        base_url = "https://services1.arcgis.com/vkTwD8kHw2woKBqM/arcgis/rest/services"
        # Query the DOC open data layer for non-migratory freshwater fish
        query_url = f"{base_url}/DOC_Non_Migratory_Freshwater_Fish_Distribution/FeatureServer/0/query"

        params = {
            "where": "1=1",
            "outFields": "*",
            "f": "geojson",
            "returnGeometry": "true",
            "resultRecordCount": 100,
        }

        # Filter by species if provided
        search_name = species.strip()
        if search_name.lower() in NZ_FISH_SPECIES:
            search_name = NZ_FISH_SPECIES[search_name.lower()]

        if search_name:
            # Try scientific name match
            params["where"] = f"UPPER(species) LIKE UPPER('%{search_name}%') OR UPPER(common_name) LIKE UPPER('%{search_name}%')"

        r = requests.get(query_url, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()

        features = data.get("features", [])
        if not features:
            # Try alternate field names
            params["where"] = f"UPPER(Species_Na) LIKE UPPER('%{search_name}%')" if search_name else "1=1"
            r = requests.get(query_url, params=params, timeout=30)
            r.raise_for_status()
            data = r.json()
            features = data.get("features", [])

        species_found = set()
        for f in features:
            props = f.get("properties", {})
            name = props.get("species", props.get("Species_Na", props.get("common_name", "unknown")))
            species_found.add(name)

        geojson_str = json.dumps(data)
        cache_key = str(uuid.uuid4())[:8]
        _geojson_cache[cache_key] = geojson_str

        return json.dumps({
            "feature_count": len(features),
            "species_found": sorted(species_found),
            "geojson_key": cache_key,
            "source": "DOC Non-migratory Freshwater Fish Distribution",
            "note": "Predicted distribution ranges for non-migratory galaxiids and mudfish",
        })
    except requests.exceptions.HTTPError as e:
        if e.response and e.response.status_code == 404:
            return json.dumps({
                "error": "DOC layer endpoint not found. The service URL may have changed — DOC is upgrading their GIS platform.",
                "fallback": "Try https://doc-deptconservation.opendata.arcgis.com/ to search manually.",
            })
        return f"Error: DOC query failed — {e}"
    except Exception as e:
        return f"Error: DOC query failed — {e}"


def search_inaturalist_fish(species: str = "", lat: float = None, lon: float = None,
                            radius_km: float = 20, limit: int = 50) -> str:
    """
    Search iNaturalist NZ for native freshwater fish observations.
    Returns citizen science records with photos, coordinates, and verified IDs.
    """
    try:
        params = {
            "place_id": 6803,  # New Zealand
            "quality_grade": "research,needs_id",
            "per_page": min(int(limit), 200),
            "order_by": "observed_on",
            "order": "desc",
        }

        # Resolve species
        search_name = species.strip()
        if search_name.lower() in NZ_FISH_SPECIES:
            search_name = NZ_FISH_SPECIES[search_name.lower()]

        if search_name:
            params["taxon_name"] = search_name
        else:
            # Default to Galaxiidae family
            params["taxon_id"] = 85001

        if lat is not None and lon is not None:
            params["lat"] = float(lat)
            params["lng"] = float(lon)
            params["radius"] = float(radius_km)

        r = requests.get("https://api.inaturalist.org/v1/observations",
                         params=params,
                         headers={"User-Agent": "openai-gis-analyst/1.0"},
                         timeout=30)
        r.raise_for_status()
        data = r.json()

        records = []
        for obs in data.get("results", []):
            taxon = obs.get("taxon", {})
            loc = obs.get("location", "")
            obs_lat, obs_lon = (loc.split(",") + ["", ""])[:2] if loc else ("", "")

            records.append({
                "species": taxon.get("name", ""),
                "common_name": taxon.get("preferred_common_name", ""),
                "conservation_status": taxon.get("conservation_status", {}).get("status", "") if taxon.get("conservation_status") else "",
                "lat": float(obs_lat) if obs_lat else None,
                "lon": float(obs_lon) if obs_lon else None,
                "date": obs.get("observed_on", ""),
                "quality": obs.get("quality_grade", ""),
                "photo_url": obs.get("photos", [{}])[0].get("url", "").replace("square", "medium") if obs.get("photos") else "",
                "observer": obs.get("user", {}).get("login", ""),
            })

        # Build GeoJSON
        features = []
        for rec in records:
            if rec["lat"] and rec["lon"]:
                features.append({
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [rec["lon"], rec["lat"]]},
                    "properties": {k: v for k, v in rec.items() if k not in ("lat", "lon")},
                })

        geojson_str = json.dumps({"type": "FeatureCollection", "features": features})
        cache_key = str(uuid.uuid4())[:8]
        _geojson_cache[cache_key] = geojson_str

        species_counts = {}
        for rec in records:
            sp = rec["common_name"] or rec["species"] or "Unknown"
            species_counts[sp] = species_counts.get(sp, 0) + 1

        return json.dumps({
            "total_results": data.get("total_results", 0),
            "returned": len(records),
            "species_summary": species_counts,
            "geojson_key": cache_key,
            "sample_records": records[:3],
            "source": "iNaturalist NZ (citizen science)",
        })
    except Exception as e:
        return f"Error: iNaturalist search failed — {e}"


def search_wilderlab_edna(species: str = "", lat: float = None, lon: float = None,
                          radius_km: float = 50, group: str = "Fish",
                          limit: int = 500) -> str:
    """
    Search Wilderlab public eDNA detections from NZ freshwater samples.
    Returns GeoJSON FeatureCollection with detection locations.
    Data: ~21k public samples, 138k fish detections (138+ species).
    Cache: local SQLite updated periodically from wilderlab.co/public-data.
    """
    try:
        db_path = Path(__file__).parent / "wilderlab_fish.db"
        if not db_path.exists():
            return "Error: Wilderlab cache not found — run cache refresh"

        import sqlite3 as _sql, math as _math

        conn = _sql.connect(db_path)
        conn.row_factory = _sql.Row

        # Build query
        conditions = []
        params = []

        if species:
            # Resolve common name to scientific if needed
            sp_lower = species.lower().strip()
            sci = NZ_FISH_SPECIES.get(sp_lower, species)
            conditions.append("(LOWER(f.name) LIKE ? OR LOWER(f.common_name) LIKE ?)")
            params += [f"%{sci.lower()}%", f"%{sp_lower}%"]

        if group and group != "Fish":
            # If caller wants non-fish groups, this function is fish-only
            pass

        if lat is not None and lon is not None:
            # Bounding box filter (fast) then Haversine in Python
            deg = radius_km / 111.0
            conditions.append("s.lat BETWEEN ? AND ? AND s.lon BETWEEN ? AND ?")
            params += [lat - deg, lat + deg, lon - deg, lon + deg]

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

        sql = f"""
            SELECT f.name, f.common_name, f.count, f.rank, f.family, f.genus,
                   s.lat, s.lon, s.collection_date, s.client_sample_id,
                   s.environment_type, s.region, s.district, s.report_url, s.uid
            FROM fish_detections f JOIN samples s ON f.uid = s.uid
            {where}
            ORDER BY s.collection_date DESC
            LIMIT {int(limit)}
        """
        rows = conn.execute(sql, params).fetchall()
        conn.close()

        if lat is not None and lon is not None:
            # Filter to true radius (haversine)
            def haversine(lat2, lon2):
                R = 6371
                dlat = _math.radians(lat2 - lat)
                dlon = _math.radians(lon2 - lon)
                a = _math.sin(dlat/2)**2 + _math.cos(_math.radians(lat)) * _math.cos(_math.radians(lat2)) * _math.sin(dlon/2)**2
                return R * 2 * _math.asin(_math.sqrt(a))
            rows = [r for r in rows if r["lat"] and r["lon"] and haversine(r["lat"], r["lon"]) <= radius_km]

        features = []
        for r in rows:
            if not r["lat"] or not r["lon"]:
                continue
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
                "properties": {
                    "species": r["name"],
                    "common_name": r["common_name"],
                    "count": r["count"],
                    "rank": r["rank"],
                    "family": r["family"],
                    "date": r["collection_date"],
                    "site": r["client_sample_id"],
                    "environment": r["environment_type"],
                    "region": r["region"],
                    "district": r["district"],
                    "report_url": r["report_url"],
                    "source": "Wilderlab eDNA",
                    "uid": r["uid"],
                },
            })

        geojson = {"type": "FeatureCollection", "features": features}
        key = uuid.uuid4().hex[:8]
        _geojson_cache[key] = json.dumps(geojson)

        species_counts = {}
        for f in features:
            sp = f["properties"]["species"]
            species_counts[sp] = species_counts.get(sp, 0) + 1

        import os as _os
        db_age_days = (
            (__import__("time").time() - _os.path.getmtime(db_path)) / 86400
        )

        return json.dumps({
            "geojson_key": key,
            "record_count": len(features),
            "species_count": len(species_counts),
            "species_summary": dict(sorted(species_counts.items(), key=lambda x: -x[1])[:15]),
            "data_source": "Wilderlab public eDNA",
            "cache_age_days": round(db_age_days, 1),
            "note": "eDNA detections — presence inferred from environmental DNA. "
                    "Use render_fish_map to visualise. "
                    f"Cache is {round(db_age_days, 1)} days old.",
        })
    except Exception as e:
        return f"Error: Wilderlab eDNA search failed — {e}"


def list_fish_species() -> str:
    """List known NZ native freshwater fish species with common and scientific names."""
    lines = ["NZ Native Freshwater Fish — Species Reference:\n"]
    for common, scientific in sorted(NZ_FISH_SPECIES.items()):
        lines.append(f"  {common.title():30s} {scientific}")
    lines.append(f"\nTotal: {len(NZ_FISH_SPECIES)} species in lookup table.")
    lines.append("Use common or scientific name with any fish search tool.")
    return "\n".join(lines)


# Species → color palette (distinguishable, colorblind-friendly)
SPECIES_COLORS = {
    "Anguilla dieffenbachii": "#2563eb",    # blue — longfin eel
    "Anguilla australis": "#7c3aed",        # violet — shortfin eel
    "Galaxias maculatus": "#059669",         # emerald — inanga
    "Galaxias fasciatus": "#d97706",         # amber — banded kokopu
    "Galaxias argenteus": "#dc2626",         # red — giant kokopu
    "Galaxias postvectis": "#be185d",        # pink — shortjaw kokopu
    "Galaxias brevipinnis": "#0891b2",       # cyan — koaro
    "Galaxias vulgaris": "#65a30d",          # lime — Canterbury galaxias
    "Galaxias paucispondylus": "#ca8a04",    # yellow — alpine galaxias
    "Galaxias divergens": "#4f46e5",         # indigo — dwarf galaxias
    "Gobiomorphus cotidianus": "#78716c",    # stone — common bully
    "Gobiomorphus breviceps": "#a8a29e",     # warm gray — upland bully
    "Gobiomorphus huttoni": "#f97316",       # orange — redfin bully
    "Gobiomorphus hubbsi": "#0ea5e9",        # sky — bluegill bully
    "Retropinna retropinna": "#14b8a6",      # teal — common smelt
    "Cheimarrichthys fosteri": "#8b5cf6",    # purple — torrentfish
    "Neochanna burrowsius": "#b45309",       # brown — Canterbury mudfish
    "Neochanna apoda": "#92400e",            # dark brown — brown mudfish
    "Neochanna diversus": "#1e3a5f",         # navy — black mudfish
    "Geotria australis": "#6d28d9",          # deep purple — lamprey
    "Salmo trutta": "#854d0e",              # tan — brown trout
    "Oncorhynchus mykiss": "#e11d48",        # rose — rainbow trout
}


def render_fish_map(geojson_key: str, centre_lat: float, centre_lon: float,
                    title: str = "Freshwater Fish", show_gbif_tiles: bool = True,
                    show_clusters: bool = True) -> str:
    """
    Render an ecology-style Leaflet map for freshwater fish data.
    Uses GBIF density tiles, MarkerCluster, species-colored dots,
    sidebar legend, and zoom-adaptive display.
    """
    try:
        import json as _json
        from string import Template

        if geojson_key not in _geojson_cache:
            return "Error: geojson_key not found — run a fish search tool first"

        geojson_data = _json.loads(_geojson_cache[geojson_key])
        features = geojson_data.get("features", [])

        # Count species for legend
        species_counts = {}
        for f in features:
            sp = f.get("properties", {}).get("species", "Unknown")
            species_counts[sp] = species_counts.get(sp, 0) + 1

        # Build common name lookup
        sci_to_common = {v: k.title() for k, v in NZ_FISH_SPECIES.items()}

        # Use Template to avoid f-string brace escaping issues with JS
        tmpl = Template(open(Path(__file__).parent / "fish_map_template.html").read())
        html = tmpl.safe_substitute(
            TITLE=title,
            SPECIES_COLORS_JSON=_json.dumps(SPECIES_COLORS),
            GEOJSON_DATA_JSON=_json.dumps(geojson_data),
            SPECIES_COUNTS_JSON=_json.dumps(species_counts),
            SCI_TO_COMMON_JSON=_json.dumps(sci_to_common),
            CENTRE_LAT=str(centre_lat),
            CENTRE_LON=str(centre_lon),
            GBIF_CHECKED="checked" if show_gbif_tiles else "",
        )

        out_path = MAPS_DIR / "current.html"
        out_path.write_text(html)

        return json.dumps({
            "viewer_url": "viewer",
            "records_rendered": len(features),
            "species_count": len(species_counts),
            "species_summary": species_counts,
            "title": title,
            "features": ["GBIF density tiles", "MarkerCluster", "species-colored dots",
                          "click-to-filter sidebar", "satellite basemap toggle"],
        })
    except Exception as e:
        return f"Error: fish map rendering failed — {e}"
