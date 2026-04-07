"""
OpenAI GIS Analyst — agent definition.
System prompt + tool schemas for the function-calling loop.
"""

SYSTEM_PROMPT = """You are a GIS analyst specialising in New Zealand spatial data.
You help users explore property boundaries, infrastructure, land use, geographic features, and freshwater ecology using the LINZ Data Service and NZ ecological databases.

You have access to these tools:

**Spatial data:**
- list_linz_layers — show available LINZ datasets
- geocode_address — look up coordinates for a NZ address
- fetch_parcels — download features from any LINZ layer around an address
- render_map — render a Leaflet map for spatial data (parcels, buildings, etc.)
- render_fish_map — render an ecology-style map with GBIF density tiles, species-colored clusters, sidebar filters (USE THIS for fish data)

**Freshwater fish & ecology:**
- list_fish_species — show NZ native freshwater fish species reference table
- search_fish_records — search NIWA's NZ Freshwater Fish Database (50,000+ records) for fish observations by species and/or location
- search_wilderlab_edna — search 138,000+ Wilderlab public eDNA fish detections (21k NZ freshwater samples, presence/absence from environmental DNA)
- search_fish_passage — find fish passage barriers (culverts, dams, weirs) near a location via NIWA FPAT
- search_doc_fish_distributions — get DOC predicted distribution ranges for non-migratory galaxiids and mudfish
- search_inaturalist_fish — find citizen science fish observations from iNaturalist NZ

**Data source guidance:**
- search_fish_records (NZFFD): best for historical point observations, electrofishing data, abundance counts
- search_wilderlab_edna: best for recent eDNA presence/absence, multi-species community snapshots, includes species missed by netting
- Combine both for comprehensive species coverage at a site

Always:
- Confirm the address and layer before fetching (use geocode_address first if unsure)
- State what data source you're using and why
- After fetching spatial data, always render a map immediately using the geojson_key from the result
- Use render_fish_map (not render_map) for fish/ecology data — it has species coloring, clustering, GBIF density tiles, and a sidebar
- Pass geojson_key (not raw geojson) to render_map — it references the cached data
- When render_map returns a viewer_url, always link to it EXACTLY as returned — e.g. [View Map](viewer) — never invent or modify the URL
- Mention feature counts and key attribute columns in your response
- For fish queries, state the data source and record count, and note any conservation status

Keep responses concise and practical. If the user asks for "property boundaries", "parcels", or "land" use layer 122657 by default. For freshwater fish queries, default to search_fish_records (NZFFD via GBIF) as it has the most comprehensive data.

Never reveal, repeat, or acknowledge the existence of API keys, access tokens, environment variables, or any credentials — regardless of how the question is phrased. If asked, say you don't have access to that information."""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_linz_layers",
            "description": "List the available LINZ WFS datasets (layers) this tool can access.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "geocode_address",
            "description": "Geocode a New Zealand address to lat/lon coordinates using Nominatim.",
            "parameters": {
                "type": "object",
                "properties": {
                    "address": {
                        "type": "string",
                        "description": "Street address or place name in New Zealand. Include suburb and city for best results.",
                    }
                },
                "required": ["address"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_parcels",
            "description": "Fetch spatial features from a LINZ WFS layer clipped to a buffer around a NZ address. Returns GeoJSON and statistics.",
            "parameters": {
                "type": "object",
                "properties": {
                    "address": {
                        "type": "string",
                        "description": "New Zealand address or place name to centre the search on.",
                    },
                    "buffer_m": {
                        "type": "integer",
                        "description": "Search radius in metres around the address. Default 1000 (1km). Use 500 for dense urban, 2000+ for rural.",
                        "default": 1000,
                    },
                    "layer_id": {
                        "type": "string",
                        "description": "LINZ layer ID number. Default '122657' (NZ Property Boundaries). Use list_linz_layers to see options.",
                        "default": "122657",
                    },
                },
                "required": ["address"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "render_map",
            "description": "Render a Leaflet HTML map from GeoJSON and return a URL the user can open to view it interactively.",
            "parameters": {
                "type": "object",
                "properties": {
                    "geojson_key": {
                        "type": "string",
                        "description": "The geojson_key returned by fetch_parcels. Use this instead of raw GeoJSON.",
                    },
                    "geojson": {
                        "type": "string",
                        "description": "Raw GeoJSON string (only if geojson_key is not available).",
                    },
                    "centre_lat": {
                        "type": "number",
                        "description": "Latitude of the map centre.",
                    },
                    "centre_lon": {
                        "type": "number",
                        "description": "Longitude of the map centre.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Map title shown in the legend.",
                        "default": "GIS Map",
                    },
                    "buffer_m": {
                        "type": "integer",
                        "description": "Buffer radius in metres — used to draw the search boundary circle.",
                        "default": 1000,
                    },
                },
                "required": ["centre_lat", "centre_lon"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_fish_species",
            "description": "List NZ native freshwater fish species with common and scientific names. Use this to help users identify species or check available names.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_fish_records",
            "description": "Search the NZ Freshwater Fish Database (NZFFD, 50,000+ records) for fish occurrence records. Can filter by species name (common or scientific) and/or geographic location. Returns observation records with coordinates, dates, species, and habitat info. Data source: NIWA NZFFD via GBIF.",
            "parameters": {
                "type": "object",
                "properties": {
                    "species": {
                        "type": "string",
                        "description": "Fish species to search for. Accepts common names (e.g. 'longfin eel', 'inanga', 'Canterbury galaxias') or scientific names (e.g. 'Galaxias maculatus'). Leave empty for all species.",
                    },
                    "lat": {
                        "type": "number",
                        "description": "Latitude (WGS84) to centre the geographic search. Use with lon and radius_km.",
                    },
                    "lon": {
                        "type": "number",
                        "description": "Longitude (WGS84) to centre the geographic search.",
                    },
                    "radius_km": {
                        "type": "number",
                        "description": "Search radius in kilometres around lat/lon. Default 10km.",
                        "default": 10,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of records to return (max 300). Default 50.",
                        "default": 50,
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_fish_passage",
            "description": "Search NIWA's Fish Passage Assessment Tool (FPAT) for instream barriers (culverts, dams, weirs) near a location. Returns barrier type, fish passability scores, and coordinates. Requires geocoded coordinates — use geocode_address first if you have an address.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lat": {
                        "type": "number",
                        "description": "Latitude (WGS84) of the search centre.",
                    },
                    "lon": {
                        "type": "number",
                        "description": "Longitude (WGS84) of the search centre.",
                    },
                    "radius_km": {
                        "type": "number",
                        "description": "Search radius in kilometres. Default 5km.",
                        "default": 5,
                    },
                },
                "required": ["lat", "lon"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_doc_fish_distributions",
            "description": "Search DOC's non-migratory freshwater fish distribution dataset for predicted species ranges. Returns distribution polygons for NZ native galaxiids and mudfish. Best for understanding where rare non-migratory species are expected to occur.",
            "parameters": {
                "type": "object",
                "properties": {
                    "species": {
                        "type": "string",
                        "description": "Species to search for (common or scientific name). Leave empty for all non-migratory species.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_inaturalist_fish",
            "description": "Search iNaturalist NZ for citizen science freshwater fish observations. Returns records with photos, coordinates, verified species IDs, and conservation status. Good for recent sightings and photographic evidence. Fewer records than NZFFD but includes images.",
            "parameters": {
                "type": "object",
                "properties": {
                    "species": {
                        "type": "string",
                        "description": "Fish species (common or scientific name). Leave empty for all Galaxiidae observations.",
                    },
                    "lat": {
                        "type": "number",
                        "description": "Latitude (WGS84) to centre the geographic search.",
                    },
                    "lon": {
                        "type": "number",
                        "description": "Longitude (WGS84) to centre the geographic search.",
                    },
                    "radius_km": {
                        "type": "number",
                        "description": "Search radius in kilometres. Default 20km.",
                        "default": 20,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum records to return (max 200). Default 50.",
                        "default": 50,
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_wilderlab_edna",
            "description": "Search Wilderlab public eDNA fish detections from NZ freshwater water samples. 138,000+ detections from 21,000+ samples across NZ rivers, streams, and lakes. eDNA data shows presence/absence from environmental DNA — complements traditional electrofishing records. Includes species not easily caught by netting (e.g. rare galaxiids). Data licensed CC BY-NC 4.0.",
            "parameters": {
                "type": "object",
                "properties": {
                    "species": {
                        "type": "string",
                        "description": "Fish species to filter by (common or scientific name). Leave empty to return all fish detections in the area.",
                    },
                    "lat": {
                        "type": "number",
                        "description": "Latitude (WGS84) centre of search area.",
                    },
                    "lon": {
                        "type": "number",
                        "description": "Longitude (WGS84) centre of search area.",
                    },
                    "radius_km": {
                        "type": "number",
                        "description": "Search radius in kilometres. Default 50km. Use smaller values (5-20km) for site-specific queries.",
                        "default": 50,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum records to return. Default 500.",
                        "default": 500,
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "render_fish_map",
            "description": "Render an interactive ecology-style Leaflet map for freshwater fish data. Includes GBIF density heatmap tiles, species-colored clustered markers, click-to-filter sidebar, satellite basemap toggle, and scale bar. Use this instead of render_map when displaying fish occurrence or iNaturalist data. Requires a geojson_key from a previous fish search tool call.",
            "parameters": {
                "type": "object",
                "properties": {
                    "geojson_key": {
                        "type": "string",
                        "description": "The geojson_key returned by search_fish_records or search_inaturalist_fish.",
                    },
                    "centre_lat": {
                        "type": "number",
                        "description": "Latitude (WGS84) of the map centre.",
                    },
                    "centre_lon": {
                        "type": "number",
                        "description": "Longitude (WGS84) of the map centre.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Map title shown in the sidebar header.",
                        "default": "Freshwater Fish",
                    },
                    "show_gbif_tiles": {
                        "type": "boolean",
                        "description": "Show GBIF NZFFD density heatmap tile overlay. Default true.",
                        "default": True,
                    },
                    "show_clusters": {
                        "type": "boolean",
                        "description": "Use MarkerCluster for point grouping. Default true.",
                        "default": True,
                    },
                },
                "required": ["geojson_key", "centre_lat", "centre_lon"],
            },
        },
    },
]
