"""
Powai, Mumbai — GIS Data Ingestion, PostGIS Raster Zonal Statistics, and
Tree Plantation & Alternative Greenery Recommendation Builder.

Reads ONLY (read-only) from existing `public.city_rasters` (city='Mumbai').
Writes ONLY to dedicated new PostGIS tables:
  - public.mumbai_study_zones
  - public.mumbai_gis_features
  - public.mumbai_plantation_candidates
  - public.mumbai_recommendation_scores

Usage:
    python -m pipeline.build_powai_plantation
"""

import json
import math
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import psycopg2
from psycopg2.extras import execute_values
from pyproj import Transformer
from shapely.geometry import LineString, Polygon, mapping
from shapely.ops import transform as shapely_transform

from api.services.database_service import DB_HOST, DB_NAME, DB_PASSWORD, DB_PORT, DB_USER
from pipeline.config import RAW_DIR

# ─── Study Area Configuration (Powai, Mumbai) ────────────────────
# Provisional study bounding box covering Powai Lake, IIT Bombay,
# Hiranandani Gardens, Powai Vihar, Chandivali, Saki Vihar Rd, Filterpada.
POWAI_BBOX = {
    "west": 72.882,
    "south": 19.102,
    "east": 72.926,
    "north": 19.144,
}
ZONE_SIZE_M = 250
CRS_WGS84 = "EPSG:4326"
CRS_UTM_MUMBAI = "EPSG:32643"  # UTM Zone 43N

# Locality reference points (reference labels ONLY — NOT official boundaries)
LOCALITY_REFERENCES = [
    ("IIT Bombay surroundings", 19.1334, 72.9133),
    ("Hiranandani Gardens", 19.1187, 72.9113),
    ("Powai Vihar", 19.1235, 72.9005),
    ("Chandivali", 19.1102, 72.8980),
    ("Saki Vihar Road surroundings", 19.1125, 72.8895),
    ("Filterpada", 19.1380, 72.9015),
    ("Powai Lake Basin", 19.1268, 72.9045),
]

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

OSM_CACHE_DIR = RAW_DIR / "powai_osm"


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def nearest_locality_ref(lat: float, lon: float) -> str:
    best_name, best_dist = "Powai Study Area (Provisional)", float("inf")
    for name, rlat, rlon in LOCALITY_REFERENCES:
        d = haversine_km(lat, lon, rlat, rlon)
        if d < best_dist:
            best_dist = d
            best_name = name
    return best_name if best_dist <= 1.8 else "Powai Outer Margin (Provisional)"


# ─── Step 1: Fetch Real OpenStreetMap Data ───────────────────────

def _overpass_fetch(query: str, label: str) -> List[Dict[str, Any]]:
    for ep in OVERPASS_ENDPOINTS:
        for attempt in range(2):
            try:
                data = urllib.parse.urlencode({"data": query}).encode("utf-8")
                req = urllib.request.Request(
                    ep,
                    data=data,
                    headers={"User-Agent": "HeatShieldAI-Powai/1.0"},
                )
                with urllib.request.urlopen(req, timeout=75) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                    els = parsed.get("elements", [])
                    print(f"  [OSM] {label}: fetched {len(els)} elements from {ep}")
                    return els
            except Exception as exc:
                print(f"  [OSM] {label} attempt {attempt + 1} on {ep} failed: {exc}")
                time.sleep(1.5)
    raise RuntimeError(f"Unable to fetch OSM category '{label}' from Overpass mirrors")


def fetch_or_load_powai_osm() -> Dict[str, List[Dict[str, Any]]]:
    OSM_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    s, w, n, e = POWAI_BBOX["south"], POWAI_BBOX["west"], POWAI_BBOX["north"], POWAI_BBOX["east"]

    queries = {
        "buildings": f'[out:json][timeout:60];way["building"]({s},{w},{n},{e});out geom;',
        "roads": f'[out:json][timeout:60];way["highway"]({s},{w},{n},{e});out geom;',
        "open_spaces": (
            f'[out:json][timeout:60];('
            f'way["leisure"~"park|garden|playground|pitch|recreation_ground|nature_reserve"]({s},{w},{n},{e});'
            f'way["landuse"~"grass|meadow|recreation_ground|forest|village_green|greenfield|brownfield"]({s},{w},{n},{e});'
            f'way["natural"~"scrub|grassland|wood"]({s},{w},{n},{e});'
            f');out geom;'
        ),
        "water": (
            f'[out:json][timeout:60];('
            f'way["natural"~"water|wetland"]({s},{w},{n},{e});'
            f'way["waterway"]({s},{w},{n},{e});'
            f');out geom;'
        ),
    }

    data_by_cat: Dict[str, List[Dict[str, Any]]] = {}
    for cat, query in queries.items():
        cache_file = OSM_CACHE_DIR / f"{cat}.json"
        if cache_file.exists() and cache_file.stat().st_size > 10:
            els = json.loads(cache_file.read_text(encoding="utf-8"))
            print(f"  [OSM] {cat}: loaded {len(els)} cached elements from {cache_file.name}")
        else:
            els = _overpass_fetch(query, cat)
            cache_file.write_text(json.dumps(els), encoding="utf-8")
        data_by_cat[cat] = els

    return data_by_cat


def _element_to_geom(el: Dict[str, Any], force_polygon: bool = False):
    pts = el.get("geometry")
    if not pts or len(pts) < 2:
        return None
    coords = [(p["lon"], p["lat"]) for p in pts]
    if force_polygon or (len(coords) >= 4 and coords[0] == coords[-1]):
        if len(coords) < 3:
            return None
        if coords[0] != coords[-1]:
            coords.append(coords[0])
        poly = Polygon(coords)
        if not poly.is_valid:
            poly = poly.buffer(0)
        return poly if not poly.is_empty else None
    line = LineString(coords)
    return line if not line.is_empty else None


# ─── Step 2: Create Separate PostGIS Tables ──────────────────────

def get_conn():
    return psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        connect_timeout=10,
    )


def create_tables(conn):
    with conn.cursor() as cur:
        cur.execute("""
            DROP TABLE IF EXISTS public.mumbai_recommendation_scores CASCADE;
            DROP TABLE IF EXISTS public.mumbai_plantation_candidates CASCADE;
            DROP TABLE IF EXISTS public.mumbai_gis_features CASCADE;
            DROP TABLE IF EXISTS public.mumbai_study_zones CASCADE;

            CREATE TABLE public.mumbai_study_zones (
                zone_id VARCHAR(32) PRIMARY KEY,
                zone_label VARCHAR(128) NOT NULL,
                locality_ref VARCHAR(128) NOT NULL,
                is_provisional BOOLEAN NOT NULL DEFAULT TRUE,
                grid_size_m INTEGER NOT NULL DEFAULT 250,
                area_km2 DOUBLE PRECISION NOT NULL,
                centroid_lat DOUBLE PRECISION NOT NULL,
                centroid_lon DOUBLE PRECISION NOT NULL,

                -- Real PostGIS raster metrics (read-only from city_rasters)
                lst_mean DOUBLE PRECISION,
                lst_max DOUBLE PRECISION,
                lst_min DOUBLE PRECISION,
                lst_valid_pixels INTEGER DEFAULT 0,
                ndvi_mean DOUBLE PRECISION,
                ndvi_min DOUBLE PRECISION,
                ndvi_max DOUBLE PRECISION,
                ndbi_mean DOUBLE PRECISION,
                ndwi_mean DOUBLE PRECISION,
                wc_tree_pct DOUBLE PRECISION DEFAULT 0,
                wc_shrub_grass_pct DOUBLE PRECISION DEFAULT 0,
                wc_cropland_pct DOUBLE PRECISION DEFAULT 0,
                wc_built_up_pct DOUBLE PRECISION DEFAULT 0,
                wc_bare_pct DOUBLE PRECISION DEFAULT 0,
                wc_water_pct DOUBLE PRECISION DEFAULT 0,
                wc_wetland_pct DOUBLE PRECISION DEFAULT 0,
                vegetation_condition VARCHAR(64),

                -- Real OSM vector metrics
                building_count INTEGER DEFAULT 0,
                building_footprint_pct DOUBLE PRECISION DEFAULT 0,
                road_count INTEGER DEFAULT 0,
                road_length_m DOUBLE PRECISION DEFAULT 0,
                road_density_km_km2 DOUBLE PRECISION DEFAULT 0,
                open_space_count INTEGER DEFAULT 0,
                open_space_pct DOUBLE PRECISION DEFAULT 0,
                water_feature_pct DOUBLE PRECISION DEFAULT 0,

                -- Recommendation & explanations
                primary_intervention VARCHAR(128),
                alternative_intervention VARCHAR(128),
                suitability_status VARCHAR(128),
                recommendation_summary TEXT,
                verification_notes TEXT,
                data_confidence VARCHAR(64),

                geom geometry(Polygon, 4326) NOT NULL
            );
            CREATE INDEX idx_mumbai_study_zones_geom
                ON public.mumbai_study_zones USING GIST (geom);

            CREATE TABLE public.mumbai_gis_features (
                feature_id SERIAL PRIMARY KEY,
                osm_id VARCHAR(64),
                feature_category VARCHAR(32) NOT NULL,
                feature_subtype VARCHAR(64),
                name VARCHAR(255),
                area_m2 DOUBLE PRECISION DEFAULT 0,
                length_m DOUBLE PRECISION DEFAULT 0,
                tags_json JSONB,
                geom geometry(Geometry, 4326) NOT NULL
            );
            CREATE INDEX idx_mumbai_gis_features_geom
                ON public.mumbai_gis_features USING GIST (geom);
            CREATE INDEX idx_mumbai_gis_features_cat
                ON public.mumbai_gis_features (feature_category);

            CREATE TABLE public.mumbai_recommendation_scores (
                zone_id VARCHAR(32) PRIMARY KEY
                    REFERENCES public.mumbai_study_zones(zone_id) ON DELETE CASCADE,
                heat_priority_score DOUBLE PRECISION NOT NULL,
                vegetation_deficit_score DOUBLE PRECISION NOT NULL,
                human_exposure_score DOUBLE PRECISION NOT NULL,
                exposure_is_proxy BOOLEAN NOT NULL DEFAULT TRUE,
                exposure_proxy_note TEXT NOT NULL,
                planting_suitability_score DOUBLE PRECISION NOT NULL,
                recommendation_score DOUBLE PRECISION NOT NULL,
                eligibility_status VARCHAR(128) NOT NULL,
                assumptions_json JSONB NOT NULL
            );

            CREATE TABLE public.mumbai_plantation_candidates (
                candidate_id VARCHAR(32) PRIMARY KEY,
                zone_id VARCHAR(32) NOT NULL
                    REFERENCES public.mumbai_study_zones(zone_id) ON DELETE CASCADE,
                osm_feature_id INTEGER,
                osm_id VARCHAR(64),
                candidate_name VARCHAR(255) NOT NULL,
                intervention_category VARCHAR(32) NOT NULL,
                intervention_label VARCHAR(128) NOT NULL,
                alternative_intervention VARCHAR(128),
                evidence_source VARCHAR(255) NOT NULL,
                suitability_status VARCHAR(128) NOT NULL,
                lst_c DOUBLE PRECISION,
                ndvi DOUBLE PRECISION,
                ndbi DOUBLE PRECISION,
                ndwi DOUBLE PRECISION,
                landcover_class INTEGER,
                heat_priority_score DOUBLE PRECISION NOT NULL,
                vegetation_deficit_score DOUBLE PRECISION NOT NULL,
                human_exposure_score DOUBLE PRECISION NOT NULL,
                planting_suitability_score DOUBLE PRECISION NOT NULL,
                recommendation_score DOUBLE PRECISION NOT NULL,
                reason TEXT NOT NULL,
                verification_required TEXT NOT NULL,
                lat DOUBLE PRECISION NOT NULL,
                lon DOUBLE PRECISION NOT NULL,
                geom geometry(Geometry, 4326) NOT NULL
            );
            CREATE INDEX idx_mumbai_candidates_geom
                ON public.mumbai_plantation_candidates USING GIST (geom);
            CREATE INDEX idx_mumbai_candidates_zone
                ON public.mumbai_plantation_candidates (zone_id);
            CREATE INDEX idx_mumbai_candidates_cat
                ON public.mumbai_plantation_candidates (intervention_category);
        """)
    conn.commit()
    print("  [DB] Created 4 separate Powai PostGIS tables with GIST spatial indexes.")


# ─── Step 3: Populate Provisional 250m Micro-Grid Zones ──────────

def populate_study_zones(conn):
    to_utm = Transformer.from_crs(CRS_WGS84, CRS_UTM_MUMBAI, always_xy=True)
    to_wgs = Transformer.from_crs(CRS_UTM_MUMBAI, CRS_WGS84, always_xy=True)

    west_u, south_u = to_utm.transform(POWAI_BBOX["west"], POWAI_BBOX["south"])
    east_u, north_u = to_utm.transform(POWAI_BBOX["east"], POWAI_BBOX["north"])

    rows = []
    idx = 1
    x = west_u
    while x < east_u:
        y = south_u
        while y < north_u:
            corners_u = [
                (x, y),
                (x + ZONE_SIZE_M, y),
                (x + ZONE_SIZE_M, y + ZONE_SIZE_M),
                (x, y + ZONE_SIZE_M),
                (x, y),
            ]
            corners_w = [to_wgs.transform(cx, cy) for cx, cy in corners_u]
            poly_w = Polygon(corners_w)
            cx_w, cy_w = to_wgs.transform(x + ZONE_SIZE_M / 2, y + ZONE_SIZE_M / 2)
            zone_id = f"POWAI_Z{idx:03d}"
            loc_ref = nearest_locality_ref(cy_w, cx_w)
            zone_label = f"Zone {idx:03d} — {loc_ref} (Provisional)"
            area_km2 = (ZONE_SIZE_M * ZONE_SIZE_M) / 1e6
            rows.append((
                zone_id, zone_label, loc_ref, True, ZONE_SIZE_M,
                area_km2, round(cy_w, 6), round(cx_w, 6), poly_w.wkt
            ))
            idx += 1
            y += ZONE_SIZE_M
        x += ZONE_SIZE_M

    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO public.mumbai_study_zones
                (zone_id, zone_label, locality_ref, is_provisional, grid_size_m,
                 area_km2, centroid_lat, centroid_lon, geom)
            VALUES %s
            """,
            rows,
            template="(%s, %s, %s, %s, %s, %s, %s, %s, ST_GeomFromText(%s, 4326))",
        )
    conn.commit()
    print(f"  [ZONES] Inserted {len(rows)} provisional {ZONE_SIZE_M}m x {ZONE_SIZE_M}m micro-grid zones.")


# ─── Step 4: Store Real OSM Features in PostGIS ──────────────────

def populate_osm_features(conn, osm_data: Dict[str, List[Dict[str, Any]]]):
    to_utm = Transformer.from_crs(CRS_WGS84, CRS_UTM_MUMBAI, always_xy=True).transform
    rows = []

    def add_feature(el, cat, subtype, force_poly):
        geom = _element_to_geom(el, force_polygon=force_poly)
        if geom is None:
            return
        tags = el.get("tags", {})
        name = tags.get("name") or tags.get("name:en")
        if name and len(name) > 250:
            name = name[:250]
        geom_utm = shapely_transform(to_utm, geom)
        area_m2 = float(geom_utm.area) if geom.geom_type in ("Polygon", "MultiPolygon") else 0.0
        length_m = float(geom_utm.length) if geom.geom_type in ("LineString", "MultiLineString") else 0.0
        rows.append((
            f"way/{el['id']}",
            cat,
            (subtype or "")[:64],
            name,
            round(area_m2, 2),
            round(length_m, 2),
            json.dumps(tags),
            geom.wkt,
        ))

    for el in osm_data["buildings"]:
        tags = el.get("tags", {})
        add_feature(el, "building", tags.get("building", "yes"), force_poly=True)

    for el in osm_data["roads"]:
        tags = el.get("tags", {})
        add_feature(el, "road", tags.get("highway", "road"), force_poly=False)

    for el in osm_data["open_spaces"]:
        tags = el.get("tags", {})
        sub = tags.get("leisure") or tags.get("landuse") or tags.get("natural") or "open_space"
        add_feature(el, "open_space", sub, force_poly=True)

    for el in osm_data["water"]:
        tags = el.get("tags", {})
        is_poly = tags.get("natural") in ("water", "wetland")
        sub = tags.get("natural") or tags.get("waterway") or "water"
        add_feature(el, "water", sub, force_poly=is_poly)

    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO public.mumbai_gis_features
                (osm_id, feature_category, feature_subtype, name, area_m2, length_m, tags_json, geom)
            VALUES %s
            """,
            rows,
            template="(%s, %s, %s, %s, %s, %s, %s::jsonb, ST_GeomFromText(%s, 4326))",
            page_size=500,
        )
    conn.commit()
    print(f"  [OSM->DB] Inserted {len(rows)} real OSM features into public.mumbai_gis_features.")


# ─── Step 5: Compute Zone Statistics from PostGIS Rasters & OSM ──

def compute_zone_raster_stats(conn):
    s, w, n, e = POWAI_BBOX["south"], POWAI_BBOX["west"], POWAI_BBOX["north"], POWAI_BBOX["east"]
    with conn.cursor() as cur:
        # 1. LST (~30m)
        print("  [RASTER] Computing Powai zone-level LST from city_rasters...")
        cur.execute(f"""
            WITH powai_tiles AS (
                SELECT rast FROM public.city_rasters
                WHERE city = 'Mumbai' AND variable = 'lst'
                  AND ST_Intersects(rast, ST_MakeEnvelope({w}, {s}, {e}, {n}, 4326))
            ),
            zone_stats AS (
                SELECT
                    z.zone_id,
                    MIN((st).min) AS min_v,
                    MAX((st).max) AS max_v,
                    SUM((st).sum) / NULLIF(SUM((st).count), 0) AS mean_v,
                    SUM((st).count)::int AS px_cnt
                FROM public.mumbai_study_zones z
                JOIN powai_tiles t ON ST_Intersects(t.rast, z.geom)
                CROSS JOIN LATERAL (
                    SELECT ST_SummaryStats(
                        ST_Clip(ST_SetBandNoDataValue(t.rast, 'NaN'::float8), z.geom, true),
                        1, true
                    ) AS st
                ) s
                WHERE (st).count > 0
                GROUP BY z.zone_id
            )
            UPDATE public.mumbai_study_zones z
            SET lst_min = ROUND(zs.min_v::numeric, 2)::float8,
                lst_max = ROUND(zs.max_v::numeric, 2)::float8,
                lst_mean = ROUND(zs.mean_v::numeric, 2)::float8,
                lst_valid_pixels = zs.px_cnt
            FROM zone_stats zs
            WHERE z.zone_id = zs.zone_id;
        """)

        # 2. NDVI, NDBI, NDWI (~10m)
        for var, col_mean, extra in [
            ("ndvi", "ndvi_mean", True),
            ("ndbi", "ndbi_mean", False),
            ("ndwi", "ndwi_mean", False),
        ]:
            print(f"  [RASTER] Computing Powai zone-level {var.upper()} from city_rasters...")
            extra_set = ", ndvi_min = ROUND(zs.min_v::numeric, 3)::float8, ndvi_max = ROUND(zs.max_v::numeric, 3)::float8" if extra else ""
            cur.execute(f"""
                WITH powai_tiles AS (
                    SELECT rast FROM public.city_rasters
                    WHERE city = 'Mumbai' AND variable = '{var}'
                      AND ST_Intersects(rast, ST_MakeEnvelope({w}, {s}, {e}, {n}, 4326))
                ),
                zone_stats AS (
                    SELECT
                        z.zone_id,
                        MIN((st).min) AS min_v,
                        MAX((st).max) AS max_v,
                        SUM((st).sum) / NULLIF(SUM((st).count), 0) AS mean_v
                    FROM public.mumbai_study_zones z
                    JOIN powai_tiles t ON ST_Intersects(t.rast, z.geom)
                    CROSS JOIN LATERAL (
                        SELECT ST_SummaryStats(
                            ST_Clip(ST_SetBandNoDataValue(t.rast, 'NaN'::float8), z.geom, true),
                            1, true
                        ) AS st
                    ) s
                    WHERE (st).count > 0
                    GROUP BY z.zone_id
                )
                UPDATE public.mumbai_study_zones z
                SET {col_mean} = ROUND(zs.mean_v::numeric, 4)::float8
                    {extra_set}
                FROM zone_stats zs
                WHERE z.zone_id = zs.zone_id;
            """)

        # 3. ESA WorldCover (~10m)
        print("  [RASTER] Computing Powai zone-level ESA WorldCover breakdown...")
        cur.execute(f"""
            WITH powai_tiles AS (
                SELECT rast FROM public.city_rasters
                WHERE city = 'Mumbai' AND variable = 'landcover'
                  AND ST_Intersects(rast, ST_MakeEnvelope({w}, {s}, {e}, {n}, 4326))
            ),
            zone_counts AS (
                SELECT
                    z.zone_id,
                    (pvc).value::int AS cls,
                    SUM((pvc).count)::bigint AS px
                FROM public.mumbai_study_zones z
                JOIN powai_tiles t ON ST_Intersects(t.rast, z.geom)
                CROSS JOIN LATERAL (
                    SELECT ST_ValueCount(ST_Clip(t.rast, z.geom, true), 1, false) AS pvc
                ) s
                WHERE (pvc).value > 0
                GROUP BY z.zone_id, (pvc).value
            ),
            zone_pivoted AS (
                SELECT
                    zone_id,
                    SUM(px)::float8 AS total_px,
                    SUM(CASE WHEN cls = 10 THEN px ELSE 0 END)::float8 AS c10,
                    SUM(CASE WHEN cls IN (20, 30) THEN px ELSE 0 END)::float8 AS c20_30,
                    SUM(CASE WHEN cls = 40 THEN px ELSE 0 END)::float8 AS c40,
                    SUM(CASE WHEN cls = 50 THEN px ELSE 0 END)::float8 AS c50,
                    SUM(CASE WHEN cls = 60 THEN px ELSE 0 END)::float8 AS c60,
                    SUM(CASE WHEN cls = 80 THEN px ELSE 0 END)::float8 AS c80,
                    SUM(CASE WHEN cls IN (90, 95) THEN px ELSE 0 END)::float8 AS c90
                FROM zone_counts
                GROUP BY zone_id
            )
            UPDATE public.mumbai_study_zones z
            SET wc_tree_pct = ROUND((zp.c10 / zp.total_px * 100)::numeric, 2)::float8,
                wc_shrub_grass_pct = ROUND((zp.c20_30 / zp.total_px * 100)::numeric, 2)::float8,
                wc_cropland_pct = ROUND((zp.c40 / zp.total_px * 100)::numeric, 2)::float8,
                wc_built_up_pct = ROUND((zp.c50 / zp.total_px * 100)::numeric, 2)::float8,
                wc_bare_pct = ROUND((zp.c60 / zp.total_px * 100)::numeric, 2)::float8,
                wc_water_pct = ROUND((zp.c80 / zp.total_px * 100)::numeric, 2)::float8,
                wc_wetland_pct = ROUND((zp.c90 / zp.total_px * 100)::numeric, 2)::float8
            FROM zone_pivoted zp
            WHERE z.zone_id = zp.zone_id;
        """)
    conn.commit()


def compute_zone_osm_metrics(conn):
    print("  [OSM] Computing per-zone building, road, open-space, and water vector metrics...")
    with conn.cursor() as cur:
        cur.execute("""
            WITH bldg AS (
                SELECT z.zone_id,
                       COUNT(DISTINCT f.feature_id) AS cnt,
                       COALESCE(SUM(ST_Area(ST_Intersection(f.geom, z.geom)::geography)), 0) AS area_m2
                FROM public.mumbai_study_zones z
                JOIN public.mumbai_gis_features f
                  ON f.feature_category = 'building' AND ST_Intersects(f.geom, z.geom)
                GROUP BY z.zone_id
            ),
            roads AS (
                SELECT z.zone_id,
                       COUNT(DISTINCT f.feature_id) AS cnt,
                       COALESCE(SUM(ST_Length(ST_Intersection(f.geom, z.geom)::geography)), 0) AS len_m
                FROM public.mumbai_study_zones z
                JOIN public.mumbai_gis_features f
                  ON f.feature_category = 'road' AND ST_Intersects(f.geom, z.geom)
                GROUP BY z.zone_id
            ),
            opens AS (
                SELECT z.zone_id,
                       COUNT(DISTINCT f.feature_id) AS cnt,
                       COALESCE(SUM(ST_Area(ST_Intersection(f.geom, z.geom)::geography)), 0) AS area_m2
                FROM public.mumbai_study_zones z
                JOIN public.mumbai_gis_features f
                  ON f.feature_category = 'open_space'
                 AND GeometryType(f.geom) IN ('POLYGON', 'MULTIPOLYGON')
                 AND ST_Intersects(f.geom, z.geom)
                GROUP BY z.zone_id
            ),
            water AS (
                SELECT z.zone_id,
                       COALESCE(SUM(ST_Area(ST_Intersection(f.geom, z.geom)::geography)), 0) AS area_m2
                FROM public.mumbai_study_zones z
                JOIN public.mumbai_gis_features f
                  ON f.feature_category = 'water'
                 AND GeometryType(f.geom) IN ('POLYGON', 'MULTIPOLYGON')
                 AND ST_Intersects(f.geom, z.geom)
                GROUP BY z.zone_id
            )
            UPDATE public.mumbai_study_zones z
            SET building_count = COALESCE(b.cnt, 0),
                building_footprint_pct = LEAST(100.0, ROUND((COALESCE(b.area_m2, 0) / (z.area_km2 * 1e6) * 100)::numeric, 2)::float8),
                road_count = COALESCE(r.cnt, 0),
                road_length_m = ROUND(COALESCE(r.len_m, 0)::numeric, 1)::float8,
                road_density_km_km2 = ROUND(((COALESCE(r.len_m, 0) / 1000.0) / z.area_km2)::numeric, 2)::float8,
                open_space_count = COALESCE(o.cnt, 0),
                open_space_pct = LEAST(100.0, ROUND((COALESCE(o.area_m2, 0) / (z.area_km2 * 1e6) * 100)::numeric, 2)::float8),
                water_feature_pct = LEAST(100.0, ROUND((COALESCE(w.area_m2, 0) / (z.area_km2 * 1e6) * 100)::numeric, 2)::float8)
            FROM public.mumbai_study_zones z2
            LEFT JOIN bldg b ON b.zone_id = z2.zone_id
            LEFT JOIN roads r ON r.zone_id = z2.zone_id
            LEFT JOIN opens o ON o.zone_id = z2.zone_id
            LEFT JOIN water w ON w.zone_id = z2.zone_id
            WHERE z.zone_id = z2.zone_id;
        """)
    conn.commit()


# ─── Step 6: Recommendation Engine & Transparent Scoring ─────────

def _veg_condition(ndvi: Optional[float], wc_water_pct: float) -> str:
    if wc_water_pct >= 50:
        return "Water Dominated"
    if ndvi is None:
        return "Unknown"
    if ndvi >= 0.45:
        return "Dense Healthy Canopy"
    if ndvi >= 0.30:
        return "Moderate Vegetation"
    if ndvi >= 0.18:
        return "Sparse Vegetation (Deficit)"
    return "Severe Vegetation Deficit"


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def run_recommendation_engine(conn):
    print("  [ENGINE] Scoring Powai zones & generating grounded plantation/alternative candidates...")
    with conn.cursor() as cur:
        cur.execute("""
            SELECT zone_id, locality_ref, lst_mean, ndvi_mean, ndbi_mean, ndwi_mean,
                   wc_tree_pct, wc_shrub_grass_pct, wc_cropland_pct, wc_built_up_pct,
                   wc_bare_pct, wc_water_pct, wc_wetland_pct,
                   building_count, building_footprint_pct, road_count, road_length_m,
                   road_density_km_km2, open_space_count, open_space_pct, water_feature_pct,
                   centroid_lat, centroid_lon
            FROM public.mumbai_study_zones
            ORDER BY zone_id;
        """)
        zones = cur.fetchall()

    lst_vals = [z[2] for z in zones if z[2] is not None]
    min_lst, max_lst = (min(lst_vals), max(lst_vals)) if lst_vals else (32.0, 48.0)
    mean_lst = sum(lst_vals) / len(lst_vals) if lst_vals else 39.8
    max_bldg_pct = max((z[14] or 0.0) for z in zones) or 1.0
    max_road_den = max((z[17] or 0.0) for z in zones) or 1.0

    exposure_note = (
        "Disclosed Proxy: Weighted OSM building footprint (60%) + road density (40%). "
        "Verified ward/grid census population data is unavailable."
    )

    zone_updates = []
    score_rows = []
    zone_lookup: Dict[str, Dict[str, Any]] = {}

    for row in zones:
        (
            zid, loc_ref, lst_m, ndvi_m, ndbi_m, ndwi_m,
            wc_tree, wc_grass, wc_crop, wc_built, wc_bare, wc_water, wc_wetland,
            b_cnt, b_pct, r_cnt, r_len, r_den, o_cnt, o_pct, w_pct, clat, clon
        ) = row

        lst_val = lst_m if lst_m is not None else mean_lst
        ndvi_val = ndvi_m if ndvi_m is not None else 0.25
        open_wc = (wc_grass or 0) + (wc_crop or 0) + (wc_bare or 0)
        water_total = (wc_water or 0) + (wc_wetland or 0)

        # Component 1: Heat Priority (35%)
        heat_score = _clamp(((lst_val - min_lst) / max(max_lst - min_lst, 0.1)) * 100.0)
        # Component 2: Vegetation Deficit (25%)
        veg_deficit = _clamp(((0.55 - ndvi_val) / 0.65) * 100.0)
        # Component 3: Human Exposure Proxy (20%)
        exposure_score = _clamp(
            0.60 * ((b_pct or 0) / max_bldg_pct * 100.0)
            + 0.40 * ((r_den or 0) / max_road_den * 100.0)
        )

        # Component 4: Eligibility & Planting Suitability (20%) — SEPARATE from Heat!
        is_water_excluded = (water_total >= 50.0) or ((w_pct or 0) >= 50.0)
        is_dense_canopy = ((wc_tree or 0) >= 65.0) and (ndvi_val >= 0.45) and (lst_val < mean_lst)

        if is_water_excluded:
            elig = "Excluded — Water Body / Wetland"
            suit_score = 0.0
            primary = "No Suitable Intervention Identified"
            alt = "Riparian Buffer Conservation Only"
            suit_status = "Not Suitable — Surface Water / Wetland"
            summary = "No suitable intervention identified from currently available data. Zone is dominated by Powai/Vihar surface water or wetland."
            verif = "Water boundary protection check only; no terrestrial plantation."
            conf = "High (ESA WorldCover + OSM Water)"
        elif is_dense_canopy:
            elig = "Excluded — Dense Healthy Canopy"
            suit_score = 0.0
            primary = "No Suitable Intervention Identified"
            alt = "Canopy Conservation & Invasive-Weed Management"
            suit_status = "Existing Dense Canopy — Planting Not Prioritized"
            summary = "No suitable intervention identified from currently available data. Zone already maintains high tree cover and cooler temperatures."
            verif = "Confirm ecological protection status."
            conf = "High (ESA WorldCover + Sentinel-2 NDVI)"
        elif (o_pct or 0) >= 3.5 or (open_wc >= 14.0 and (wc_built or 0) < 55.0):
            elig = "Eligible — Mapped Open/Bare Ground (Preliminary)"
            suit_score = _clamp(25.0 + (o_pct or 0) * 1.8 + open_wc * 1.4)
            primary = "Direct Tree Plantation"
            alt = "Roadside Planters / Building Greenery (if private/restricted)"
            suit_status = "Preliminary Ground Candidate — Field Verification Required"
            summary = (
                f"Mapped open/grass/bare land ({o_pct:.1f}% OSM open space, {open_wc:.1f}% WorldCover open/bare) "
                f"combined with {lst_val:.1f}°C LST and NDVI {ndvi_val:.2f} indicates potential ground-level planting."
            )
            verif = "Verify land ownership, municipal/IIT/society permission, soil depth, and underground utilities."
            conf = "Moderate (10m WorldCover + OSM Open Spaces)"
        elif (b_cnt or 0) >= 2 and ((b_pct or 0) >= 12.0 or (wc_built or 0) >= 35.0) and (lst_val >= 37.0 or veg_deficit >= 40.0):
            elig = "Ground Ineligible — Building Alternative Suggested"
            suit_score = _clamp(22.0 + (b_pct or 0) * 1.3 + (wc_built or 0) * 0.25)
            primary = "Building-Integrated Greenery (Rooftop / Vertical)"
            alt = "Roadside Planters / Container Greenery"
            suit_status = "Ground Unsuitable — Preliminary Building Greenery Opportunity"
            summary = (
                f"Direct tree plantation: Not recommended based on available mapped evidence "
                f"(limited open space: {o_pct:.1f}%, built-up: {wc_built:.1f}%). "
                f"Alternative: Rooftop gardens or vertical green facades on {b_cnt} mapped building footprints."
            )
            verif = "Structural roof load capacity, waterproofing, access, and owner/housing society permission NOT verified."
            conf = "Moderate (OSM Buildings + 10m NDBI/WorldCover)"
        elif (r_cnt or 0) >= 2 and (r_len or 0) >= 150.0 and (lst_val >= 37.5 or veg_deficit >= 45.0):
            elig = "Ground Constrained — Roadside Planter Alternative"
            suit_score = _clamp(18.0 + (r_den or 0) * 1.6)
            primary = "Roadside & Space-Constrained Greenery"
            alt = "Vertical Greenery on Adjacent Facades"
            suit_status = "Ground Constrained — Preliminary Corridor Opportunity"
            summary = (
                f"Direct tree plantation: Not recommended based on available mapped evidence. "
                f"Alternative: Roadside planters, median greenery, or pocket containers along {r_len:.0f} m of mapped roads."
            )
            verif = "Road width, ≥1.5 m pedestrian clearance, underground utilities, traffic sightlines, and BMC approval required."
            conf = "Low-Moderate (OSM Road Network + 30m LST)"
        else:
            elig = "Insufficient Mapped Evidence"
            suit_score = 0.0
            primary = "No Suitable Intervention Identified"
            alt = "Field Reconnaissance Required"
            suit_status = "Insufficient Data for Preliminary Recommendation"
            summary = "No suitable intervention identified from currently available data."
            verif = "On-site survey required to assess unmapped open soil, building roofs, or street margins."
            conf = "Low (Sparse OSM Vector Coverage)"

        rec_score = round(
            heat_score * 0.35 + veg_deficit * 0.25 + exposure_score * 0.20 + suit_score * 0.20,
            1,
        )
        veg_cond = _veg_condition(ndvi_m, water_total)

        zone_updates.append((
            veg_cond, primary, alt, suit_status, summary, verif, conf, zid
        ))

        assumptions = {
            "weights": {"heat_priority": 0.35, "vegetation_deficit": 0.25, "human_exposure": 0.20, "planting_suitability": 0.20},
            "lst_normalization_range_c": [round(min_lst, 2), round(max_lst, 2)],
            "ndvi_target_threshold": 0.55,
            "exposure_proxy_used": True,
            "exposure_proxy_formula": "0.60 * norm(building_footprint_pct) + 0.40 * norm(road_density)",
            "suitability_kept_separate_from_heat": True,
        }
        score_rows.append((
            zid,
            round(heat_score, 1),
            round(veg_deficit, 1),
            round(exposure_score, 1),
            True,
            exposure_note,
            round(suit_score, 1),
            rec_score,
            elig,
            json.dumps(assumptions),
        ))

        zone_lookup[zid] = {
            "locality_ref": loc_ref,
            "lst_val": lst_val,
            "ndvi_val": ndvi_val,
            "ndbi_val": ndbi_m,
            "ndwi_val": ndwi_m,
            "heat_score": round(heat_score, 1),
            "veg_deficit": round(veg_deficit, 1),
            "exposure_score": round(exposure_score, 1),
            "suit_score": round(suit_score, 1),
            "rec_score": rec_score,
            "elig": elig,
            "primary": primary,
            "o_pct": o_pct or 0.0,
            "wc_built": wc_built or 0.0,
            "open_wc": open_wc,
            "clat": clat,
            "clon": clon,
        }

    with conn.cursor() as cur:
        cur.executemany("""
            UPDATE public.mumbai_study_zones
            SET vegetation_condition = %s,
                primary_intervention = %s,
                alternative_intervention = %s,
                suitability_status = %s,
                recommendation_summary = %s,
                verification_notes = %s,
                data_confidence = %s
            WHERE zone_id = %s;
        """, zone_updates)

        execute_values(
            cur,
            """
            INSERT INTO public.mumbai_recommendation_scores
                (zone_id, heat_priority_score, vegetation_deficit_score, human_exposure_score,
                 exposure_is_proxy, exposure_proxy_note, planting_suitability_score,
                 recommendation_score, eligibility_status, assumptions_json)
            VALUES %s
            """,
            score_rows,
            template="(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)",
        )
    conn.commit()

    # ─── Candidate Extraction Grounded in Real OSM + PostGIS Raster Pixels ───
    _generate_grounded_candidates(conn, zone_lookup)


def _generate_grounded_candidates(conn, zone_lookup: Dict[str, Dict[str, Any]]):
    s, w, n, e = POWAI_BBOX["south"], POWAI_BBOX["west"], POWAI_BBOX["north"], POWAI_BBOX["east"]
    candidates = []
    cand_idx = 1

    with conn.cursor() as cur:
        # 1. Direct Tree Plantation candidates from real OSM open spaces
        cur.execute(f"""
            WITH lst_tiles AS (
                SELECT rast FROM public.city_rasters
                WHERE city='Mumbai' AND variable='lst'
                  AND ST_Intersects(rast, ST_MakeEnvelope({w},{s},{e},{n},4326))
            ),
            ndvi_tiles AS (
                SELECT rast FROM public.city_rasters
                WHERE city='Mumbai' AND variable='ndvi'
                  AND ST_Intersects(rast, ST_MakeEnvelope({w},{s},{e},{n},4326))
            )
            SELECT DISTINCT ON (f.feature_id)
                f.feature_id, f.osm_id, f.feature_subtype, f.name, f.area_m2,
                z.zone_id,
                ST_Y(ST_PointOnSurface(f.geom)) AS lat,
                ST_X(ST_PointOnSurface(f.geom)) AS lon,
                ST_AsText(ST_PointOnSurface(f.geom)) AS pt_wkt,
                (SELECT ST_Value(lt.rast, ST_PointOnSurface(f.geom)) FROM lst_tiles lt WHERE ST_Intersects(lt.rast, ST_PointOnSurface(f.geom)) LIMIT 1) AS pt_lst,
                (SELECT ST_Value(nt.rast, ST_PointOnSurface(f.geom)) FROM ndvi_tiles nt WHERE ST_Intersects(nt.rast, ST_PointOnSurface(f.geom)) LIMIT 1) AS pt_ndvi
            FROM public.mumbai_gis_features f
            JOIN public.mumbai_study_zones z ON ST_Intersects(ST_PointOnSurface(f.geom), z.geom)
            WHERE f.feature_category = 'open_space'
              AND f.area_m2 >= 250
              AND z.primary_intervention = 'Direct Tree Plantation'
            ORDER BY f.feature_id, f.area_m2 DESC;
        """)
        for fid, osm_id, sub, name, area_m2, zid, lat, lon, pt_wkt, pt_lst, pt_ndvi in cur.fetchall():
            zinfo = zone_lookup[zid]
            lst_v = float(pt_lst) if pt_lst is not None and not math.isnan(pt_lst) else zinfo["lst_val"]
            ndvi_v = float(pt_ndvi) if pt_ndvi is not None and not math.isnan(pt_ndvi) else zinfo["ndvi_val"]
            if ndvi_v >= 0.55 and lst_v < 37.5:
                continue  # Already lush & cool
            label = name if name else f"Mapped {sub.replace('_', ' ').title()} (OSM)"
            candidates.append((
                f"CAND_{cand_idx:04d}", zid, fid, osm_id, label,
                "direct_tree", "Direct Tree Plantation",
                "Native shade-tree clusters + permeable soil pit",
                f"OSM open_space ({sub}, {area_m2:.0f} m²) + 30m LST + 10m NDVI",
                "Preliminary Open-Space Candidate — Ownership & Soil Check Required",
                round(lst_v, 2), round(ndvi_v, 3), zinfo["ndbi_val"], zinfo["ndwi_val"], 30,
                zinfo["heat_score"], zinfo["veg_deficit"], zinfo["exposure_score"],
                zinfo["suit_score"], zinfo["rec_score"],
                f"Mapped OSM {sub} ({area_m2:.0f} m²) experiencing {lst_v:.1f}°C LST and NDVI {ndvi_v:.2f} in {zinfo['locality_ref']}.",
                "Field check required: public/institutional ownership, soil depth ≥1.2m, underground utilities, and planting permission.",
                round(lat, 6), round(lon, 6), pt_wkt,
            ))
            cand_idx += 1

        # 2. Direct Tree candidates from real ESA WorldCover bare/grass pixels where OSM lacked polygon tags
        cur.execute(f"""
            WITH lc_tiles AS (
                SELECT rast FROM public.city_rasters
                WHERE city='Mumbai' AND variable='landcover'
                  AND ST_Intersects(rast, ST_MakeEnvelope({w},{s},{e},{n},4326))
            )
            SELECT DISTINCT ON (z.zone_id)
                z.zone_id,
                (px).val::int AS lc_cls,
                ST_Y((px).geom) AS lat,
                ST_X((px).geom) AS lon,
                ST_AsText((px).geom) AS pt_wkt
            FROM public.mumbai_study_zones z
            JOIN lc_tiles t ON ST_Intersects(t.rast, z.geom)
            CROSS JOIN LATERAL (
                SELECT (ST_PixelAsCentroids(ST_Clip(t.rast, z.geom, true), 1)).*
            ) px
            WHERE z.primary_intervention = 'Direct Tree Plantation'
              AND z.open_space_count = 0
              AND (px).val IN (30, 40, 60)
              AND NOT EXISTS (
                  SELECT 1 FROM public.mumbai_gis_features b
                  WHERE b.feature_category IN ('building', 'water')
                    AND ST_Intersects(b.geom, (px).geom)
              )
            ORDER BY z.zone_id, (CASE WHEN (px).val = 60 THEN 1 WHEN (px).val = 30 THEN 2 ELSE 3 END);
        """)
        lc_names = {30: "Grassland Pixel (ESA WorldCover)", 40: "Cropland/Open Pixel (ESA WorldCover)", 60: "Bare/Sparse Land Pixel (ESA WorldCover)"}
        for zid, lc_cls, lat, lon, pt_wkt in cur.fetchall():
            zinfo = zone_lookup[zid]
            candidates.append((
                f"CAND_{cand_idx:04d}", zid, None, None, lc_names.get(lc_cls, "Open Land Pixel"),
                "direct_tree", "Direct Tree Plantation",
                "Native tree plantation or pocket grove (if land accessible)",
                f"ESA WorldCover class {lc_cls} (10m) + 30m LST (no OSM building/water overlap)",
                "Preliminary Satellite-Detected Open Land — Verification Required",
                zinfo["lst_val"], zinfo["ndvi_val"], zinfo["ndbi_val"], zinfo["ndwi_val"], lc_cls,
                zinfo["heat_score"], zinfo["veg_deficit"], zinfo["exposure_score"],
                zinfo["suit_score"], zinfo["rec_score"],
                f"Satellite landcover detects unbuilt open/bare/grass patch ({lc_names.get(lc_cls)}) with {zinfo['lst_val']:.1f}°C LST.",
                "Not verified as public land: verify parcel boundary, ownership, soil depth, and utility clearance.",
                round(lat, 6), round(lon, 6), pt_wkt,
            ))
            cand_idx += 1

        # 3. Building-Integrated Greenery candidates (Rooftop & Vertical) from real OSM buildings
        cur.execute("""
            SELECT ranked.feature_id, ranked.osm_id, ranked.feature_subtype, ranked.name, ranked.area_m2,
                   ranked.zone_id, ranked.lat, ranked.lon, ranked.pt_wkt
            FROM (
                SELECT f.feature_id, f.osm_id, f.feature_subtype, f.name, f.area_m2,
                       z.zone_id,
                       ST_Y(ST_PointOnSurface(f.geom)) AS lat,
                       ST_X(ST_PointOnSurface(f.geom)) AS lon,
                       ST_AsText(ST_PointOnSurface(f.geom)) AS pt_wkt,
                       ROW_NUMBER() OVER (PARTITION BY z.zone_id ORDER BY f.area_m2 DESC) AS rn
                FROM public.mumbai_gis_features f
                JOIN public.mumbai_study_zones z ON ST_Intersects(ST_PointOnSurface(f.geom), z.geom)
                WHERE f.feature_category = 'building'
                  AND f.area_m2 >= 150
                  AND z.primary_intervention IN ('Building-Integrated Greenery (Rooftop / Vertical)', 'Direct Tree Plantation')
                  AND z.lst_mean >= 37.0
            ) ranked
            WHERE ranked.rn <= 2;
        """)
        for fid, osm_id, sub, name, area_m2, zid, lat, lon, pt_wkt in cur.fetchall():
            zinfo = zone_lookup[zid]
            is_rooftop = area_m2 >= 450
            icat = "rooftop_green" if is_rooftop else "vertical_greenery"
            ilabel = "Rooftop Garden / Green Roof" if is_rooftop else "Vertical Garden / Green Facade"
            alt = "Cool Roof Coating + Container Planters" if is_rooftop else "Rooftop Planters / Trellis Shading"
            bname = name if name else f"Building Footprint ({sub or 'yes'}, {area_m2:.0f} m²)"
            candidates.append((
                f"CAND_{cand_idx:04d}", zid, fid, osm_id, bname,
                icat, ilabel, alt,
                f"OSM building footprint ({area_m2:.0f} m²) + high built-up heat ({zinfo['lst_val']:.1f}°C)",
                "Preliminary Building Screening — Structural & Permission Unverified",
                zinfo["lst_val"], zinfo["ndvi_val"], zinfo["ndbi_val"], zinfo["ndwi_val"], 50,
                zinfo["heat_score"], zinfo["veg_deficit"], zinfo["exposure_score"],
                zinfo["suit_score"], zinfo["rec_score"],
                f"Direct ground plantation limited (open space {zinfo['o_pct']:.1f}%). Building footprint ({area_m2:.0f} m²) sits in {zinfo['lst_val']:.1f}°C thermal hotspot.",
                "Structural engineer load audit, waterproofing/drainage assessment, and building owner/society NOC required.",
                round(lat, 6), round(lon, 6), pt_wkt,
            ))
            cand_idx += 1

        # 4. Roadside & Space-Constrained Greenery from real OSM roads
        cur.execute("""
            SELECT ranked.feature_id, ranked.osm_id, ranked.feature_subtype, ranked.name, ranked.length_m,
                   ranked.zone_id, ranked.lat, ranked.lon, ranked.pt_wkt
            FROM (
                SELECT f.feature_id, f.osm_id, f.feature_subtype, f.name, f.length_m,
                       z.zone_id,
                       ST_Y(ST_LineInterpolatePoint(f.geom, 0.5)) AS lat,
                       ST_X(ST_LineInterpolatePoint(f.geom, 0.5)) AS lon,
                       ST_AsText(ST_LineInterpolatePoint(f.geom, 0.5)) AS pt_wkt,
                       ROW_NUMBER() OVER (PARTITION BY z.zone_id ORDER BY f.length_m DESC) AS rn
                FROM public.mumbai_gis_features f
                JOIN public.mumbai_study_zones z ON ST_Intersects(ST_LineInterpolatePoint(f.geom, 0.5), z.geom)
                WHERE f.feature_category = 'road'
                  AND f.feature_subtype IN ('primary', 'secondary', 'tertiary', 'residential', 'unclassified')
                  AND f.length_m >= 60
                  AND z.lst_mean >= 37.8
                  AND z.ndvi_mean < 0.35
                  AND z.primary_intervention != 'No Suitable Intervention Identified'
            ) ranked
            WHERE ranked.rn <= 1;
        """)
        for fid, osm_id, sub, name, length_m, zid, lat, lon, pt_wkt in cur.fetchall():
            zinfo = zone_lookup[zid]
            rname = name if name else f"{sub.title()} Road Corridor ({length_m:.0f} m)"
            candidates.append((
                f"CAND_{cand_idx:04d}", zid, fid, osm_id, f"Roadside: {rname}",
                "roadside_planter", "Roadside Planters / Median Greenery",
                "Adjacent building facade vertical greening",
                f"OSM {sub} road ({length_m:.0f} m) + LST {zinfo['lst_val']:.1f}°C + NDVI {zinfo['ndvi_val']:.2f}",
                "Preliminary Corridor Suggestion — Footpath & Utility Check Required",
                zinfo["lst_val"], zinfo["ndvi_val"], zinfo["ndbi_val"], zinfo["ndwi_val"], 50,
                zinfo["heat_score"], zinfo["veg_deficit"], zinfo["exposure_score"],
                zinfo["suit_score"], zinfo["rec_score"],
                f"High surface heat ({zinfo['lst_val']:.1f}°C) and low canopy (NDVI {zinfo['ndvi_val']:.2f}) along mapped {sub} road corridor.",
                "Verify road/footpath width (≥1.5 m clear walkway), underground utilities, traffic sightlines, and BMC permission.",
                round(lat, 6), round(lon, 6), pt_wkt,
            ))
            cand_idx += 1

        execute_values(
            cur,
            """
            INSERT INTO public.mumbai_plantation_candidates
                (candidate_id, zone_id, osm_feature_id, osm_id, candidate_name,
                 intervention_category, intervention_label, alternative_intervention,
                 evidence_source, suitability_status, lst_c, ndvi, ndbi, ndwi,
                 landcover_class, heat_priority_score, vegetation_deficit_score,
                 human_exposure_score, planting_suitability_score, recommendation_score,
                 reason, verification_required, lat, lon, geom)
            VALUES %s
            """,
            candidates,
            template="(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, ST_GeomFromText(%s, 4326))",
            page_size=500,
        )
    conn.commit()
    print(f"  [CANDIDATES] Inserted {len(candidates)} grounded intervention candidates.")


def run():
    print("=" * 64)
    print("  HeatShield AI — Powai, Mumbai GIS & Plantation Pipeline")
    print("=" * 64)
    osm_data = fetch_or_load_powai_osm()
    conn = get_conn()
    try:
        create_tables(conn)
        populate_study_zones(conn)
        populate_osm_features(conn, osm_data)
        compute_zone_raster_stats(conn)
        compute_zone_osm_metrics(conn)
        run_recommendation_engine(conn)
    finally:
        conn.close()
    print("=" * 64)
    print("  Pipeline completed successfully!")
    print("=" * 64)


if __name__ == "__main__":
    run()
