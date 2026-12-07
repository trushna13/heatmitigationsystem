"""
Individual Grid Square Workspace & Plantation Simulation Service for Powai, Mumbai.

Provides strictly zone-scoped PostGIS vector/raster extraction, GIS-derived
plantation opportunities, reliable species metadata, deterministic placement
simulation, Before/After canopy metrics, and Maharashtra/BMC benchmark cost estimates.
"""

import json
import math
from typing import Any, Dict, List, Optional

from pyproj import Transformer
from shapely.geometry import LineString, Point, Polygon, mapping, shape
from shapely.ops import transform as shapely_transform, unary_union

from api.services.database_service import get_db_connection
from api.services.mumbai_scenarios_service import USABLE_LAYOUT_FACTOR, get_zone_detail

CRS_WGS84 = "EPSG:4326"
CRS_UTM = "EPSG:32643"

_TO_UTM = Transformer.from_crs(CRS_WGS84, CRS_UTM, always_xy=True).transform
_TO_WGS = Transformer.from_crs(CRS_UTM, CRS_WGS84, always_xy=True).transform

# Indicative Maharashtra Forest Department / BMC Garden Dept urban plantation benchmarks (Dec 2026)
COST_RATE_SOURCE = (
    "Indicative planning benchmark derived from Maharashtra Forest Department & BMC Garden Department "
    "urban plantation norms (reference compiled Dec 2026); actual tender/nursery quotes required."
)

COST_RATES = {
    "open_ground_tree": {
        "sapling_inr": 120,
        "planting_labour_inr": 280,
        "soil_prep_inr": 180,
        "initial_maintenance_inr": 420,
        "recurring_annual_inr": 250,
        "assumptions": "Assumes 5–6 ft nursery sapling, 0.6–1.0 m³ soft-soil pit, FYM/manure mix, bamboo/mesh guard, and Year-1 watering.",
    },
    "roadside_shrub": {
        "sapling_inr": 60,
        "planting_labour_inr": 180,
        "soil_prep_inr": 220,
        "initial_maintenance_inr": 150,
        "recurring_annual_inr": 140,
        "assumptions": "Assumes road-verge shrub/planter bed media; excludes concrete breaking or heavy precast kerb boxes.",
    },
    "building_planter": {
        "sapling_inr": 75,
        "planting_labour_inr": 350,
        "soil_prep_inr": 300,
        "initial_maintenance_inr": 225,
        "recurring_annual_inr": 220,
        "assumptions": "Assumes modular rooftop/facade planter unit with lightweight coco-peat substrate; excludes waterproofing or structural retrofits.",
    },
}

SPECIES_CATALOG: Dict[str, Dict[str, Any]] = {
    "neem": {
        "species_id": "neem",
        "common_name": "Neem",
        "scientific_name": "Azadirachta indica",
        "image_url": "/plants/neem.svg",
        "category": "open_ground_large",
        "mature_height_m": "12–18 m",
        "canopy_spread_m": "8–12 m",
        "canopy_radius_m": 4.5,
        "spacing_m2": 36.0,
        "water_needs": "Low–Moderate (regular watering first 2 dry seasons)",
        "maintenance_level": "Low",
        "root_notes": "Deep taproot system; maintain ≥4–5 m clearance from walls, pavements, and underground drains.",
        "reason": "Drought-hardy native shade tree well suited to hot open plots in Mumbai.",
        "cost_profile": "open_ground_tree",
    },
    "karanj": {
        "species_id": "karanj",
        "common_name": "Karanj / Indian Beech",
        "scientific_name": "Pongamia pinnata",
        "image_url": "/plants/karanj.svg",
        "category": "open_ground_large",
        "mature_height_m": "10–15 m",
        "canopy_spread_m": "8–10 m",
        "canopy_radius_m": 4.2,
        "spacing_m2": 25.0,
        "water_needs": "Moderate (tolerates monsoon saturation and coastal humidity)",
        "maintenance_level": "Low",
        "root_notes": "Spreading roots; plant in open ground ≥4 m away from building foundations and kerbs.",
        "reason": "Native to coastal Maharashtra with strong heat tolerance and dense shade canopy.",
        "cost_profile": "open_ground_tree",
    },
    "tamhan": {
        "species_id": "tamhan",
        "common_name": "Tamhan / Pride of India",
        "scientific_name": "Lagerstroemia speciosa",
        "image_url": "/plants/tamhan.svg",
        "category": "open_ground_large",
        "mature_height_m": "8–12 m",
        "canopy_spread_m": "6–9 m",
        "canopy_radius_m": 3.8,
        "spacing_m2": 25.0,
        "water_needs": "Moderate (prefers seasonal moisture in humid coastal climate)",
        "maintenance_level": "Moderate",
        "root_notes": "Moderate root spread; requires ≥1.2 m deep prepared pit away from paving.",
        "reason": "Maharashtra state tree suited to parks and institutional lawns in Powai.",
        "cost_profile": "open_ground_tree",
    },
    "arjun": {
        "species_id": "arjun",
        "common_name": "Arjun",
        "scientific_name": "Terminalia arjuna",
        "image_url": "/plants/arjun.svg",
        "category": "open_ground_large",
        "mature_height_m": "15–20 m",
        "canopy_spread_m": "10–14 m",
        "canopy_radius_m": 5.0,
        "spacing_m2": 36.0,
        "water_needs": "Moderate–High (performs best near lake/moist soils)",
        "maintenance_level": "Low",
        "root_notes": "Wide moisture-seeking roots; keep ≥8 m from paved paths and retaining walls.",
        "reason": "Well suited to moist buffer zones near Powai Lake and Vihar Lake tributaries.",
        "cost_profile": "open_ground_tree",
    },
    "bakul": {
        "species_id": "bakul",
        "common_name": "Bakul",
        "scientific_name": "Mimusops elengi",
        "image_url": "/plants/bakul.svg",
        "category": "open_ground_compact",
        "mature_height_m": "6–10 m",
        "canopy_spread_m": "5–7 m",
        "canopy_radius_m": 3.0,
        "spacing_m2": 16.0,
        "water_needs": "Moderate (summer irrigation in years 1–2)",
        "maintenance_level": "Moderate",
        "root_notes": "Compact root zone; suitable for moderate spaces with ≥3 m setback from buildings.",
        "reason": "Dense evergreen crown delivers localized cooling without excessive spread.",
        "cost_profile": "open_ground_tree",
    },
    "ashok": {
        "species_id": "ashok",
        "common_name": "Sita Ashok",
        "scientific_name": "Saraca asoca",
        "image_url": "/plants/ashok.svg",
        "category": "open_ground_compact",
        "mature_height_m": "6–9 m",
        "canopy_spread_m": "4–6 m",
        "canopy_radius_m": 2.5,
        "spacing_m2": 16.0,
        "water_needs": "Moderate (well-drained loamy soil)",
        "maintenance_level": "Moderate",
        "root_notes": "Non-aggressive root system appropriate for smaller open pockets and courtyard edges.",
        "reason": "Native compact shade tree that avoids structural interference near buildings.",
        "cost_profile": "open_ground_tree",
    },
    "kanchan": {
        "species_id": "kanchan",
        "common_name": "Kanchan / Purple Orchid Tree",
        "scientific_name": "Bauhinia purpurea",
        "image_url": "/plants/kanchan.svg",
        "category": "open_ground_compact",
        "mature_height_m": "5–8 m",
        "canopy_spread_m": "4–6 m",
        "canopy_radius_m": 2.5,
        "spacing_m2": 16.0,
        "water_needs": "Low–Moderate once established",
        "maintenance_level": "Moderate",
        "root_notes": "Lighter root spread suitable for narrower residential/campus open spaces.",
        "reason": "Compact form fits constrained plots where large canopy trees would crowd structures.",
        "cost_profile": "open_ground_tree",
    },
    "tecoma": {
        "species_id": "tecoma",
        "common_name": "Yellow Bells (Roadside Shrub)",
        "scientific_name": "Tecoma stans",
        "image_url": "/plants/tecoma.svg",
        "category": "roadside",
        "mature_height_m": "2–4 m",
        "canopy_spread_m": "1.5–2.5 m",
        "canopy_radius_m": 1.0,
        "spacing_m2": 4.0,
        "water_needs": "Low–Moderate (heat & exhaust tolerant)",
        "maintenance_level": "Low",
        "root_notes": "Shallow non-destructive roots; avoids pavement uplift and underground cables.",
        "reason": "Selected instead of large trees to prevent root damage and traffic sightline obstruction along narrow road corridors.",
        "cost_profile": "roadside_shrub",
    },
    "bougainvillea": {
        "species_id": "bougainvillea",
        "common_name": "Bougainvillea (Planter / Median)",
        "scientific_name": "Bougainvillea spectabilis",
        "image_url": "/plants/bougainvillea.svg",
        "category": "roadside",
        "mature_height_m": "1.5–3 m (pruned)",
        "canopy_spread_m": "1.5–2 m",
        "canopy_radius_m": 0.9,
        "spacing_m2": 3.0,
        "water_needs": "Low (hardy in reflected asphalt heat)",
        "maintenance_level": "Moderate",
        "root_notes": "Container-friendly root ball; suitable where subsurface utilities prohibit deep pits.",
        "reason": "Thrives in high radiant road heat with minimal soil volume and regular pruning.",
        "cost_profile": "roadside_shrub",
    },
    "hibiscus": {
        "species_id": "hibiscus",
        "common_name": "Hibiscus (Road-Edge Buffer)",
        "scientific_name": "Hibiscus rosa-sinensis",
        "image_url": "/plants/hibiscus.svg",
        "category": "roadside",
        "mature_height_m": "1.5–3 m",
        "canopy_spread_m": "1.5–2 m",
        "canopy_radius_m": 0.9,
        "spacing_m2": 3.0,
        "water_needs": "Moderate",
        "maintenance_level": "Moderate",
        "root_notes": "Shallow fibrous roots suitable for narrow ≥1 m verges or raised planters.",
        "reason": "Compact leafy shrub suited to pedestrian-edge greenery without blocking street lighting.",
        "cost_profile": "roadside_shrub",
    },
    "rooftop_mix": {
        "species_id": "rooftop_mix",
        "common_name": "Vetiver & Portulaca Rooftop Mix",
        "scientific_name": "Chrysopogon zizanioides / Portulaca",
        "image_url": "/plants/rooftop_mix.svg",
        "category": "building_alternative",
        "mature_height_m": "0.2–0.8 m",
        "canopy_spread_m": "0.5–1.0 m",
        "canopy_radius_m": 0.45,
        "spacing_m2": 1.0,
        "water_needs": "Low–Moderate (drip-irrigated lightweight media)",
        "maintenance_level": "High",
        "root_notes": "Shallow fibrous roots in modular planters with root-barrier membrane; zero ground excavation.",
        "reason": "Alternative cooling greenery where ground space is occupied by buildings (requires structural audit).",
        "cost_profile": "building_planter",
    },
}


def _species_list_for_opportunity(
    opp_type: str,
    usable_area_m2: float,
    nearest_bldg_m: Optional[float],
    nearest_water_m: Optional[float],
) -> List[Dict[str, Any]]:
    if opp_type == "open_ground":
        is_large = usable_area_m2 >= 1500.0 and (nearest_bldg_m is None or nearest_bldg_m >= 5.0)
        if is_large:
            keys = ["neem", "karanj", "tamhan"]
            if nearest_water_m is not None and nearest_water_m <= 250.0:
                keys.append("arjun")
            keys.append("bakul")
        else:
            keys = ["bakul", "ashok", "kanchan"]
    elif opp_type == "roadside":
        keys = ["tecoma", "bougainvillea", "hibiscus"]
    else:
        keys = ["rooftop_mix", "bougainvillea"]
    return [SPECIES_CATALOG[k] for k in keys]


def _fc(features: List[Dict[str, Any]], meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    res: Dict[str, Any] = {"type": "FeatureCollection", "features": features}
    if meta:
        res["metadata"] = meta
    return res


def get_zone_workspace(zone_id: str) -> Optional[Dict[str, Any]]:
    """
    Retrieve strictly zone-scoped GIS layers, 10 m WorldCover existing vegetation,
    residual open-ground patches, and GIS-derived plantation opportunities.
    """
    zone = get_zone_detail(zone_id)
    if not zone:
        return None

    zone_geom_json = zone["geometry"]
    boundary_fc = _fc([
        {
            "type": "Feature",
            "geometry": zone_geom_json,
            "properties": {"zone_id": zone["zone_id"], "zone_label": zone["zone_label"]},
        }
    ])

    buildings_feats: List[Dict[str, Any]] = []
    roads_feats: List[Dict[str, Any]] = []
    footpaths_feats: List[Dict[str, Any]] = []
    open_spaces_feats: List[Dict[str, Any]] = []
    water_feats: List[Dict[str, Any]] = []
    existing_veg_feats: List[Dict[str, Any]] = []
    potential_area_feats: List[Dict[str, Any]] = []
    opportunities: List[Dict[str, Any]] = []

    footpath_subtypes = {"footway", "path", "pedestrian", "steps", "cycleway"}

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            # 1. Clipped OSM vector features strictly inside the selected square
            cur.execute("""
                SELECT f.feature_id, f.osm_id, f.feature_category, f.feature_subtype, f.name,
                       ROUND(CASE WHEN GeometryType(ST_Intersection(f.geom, z.geom)) IN ('POLYGON','MULTIPOLYGON')
                             THEN ST_Area(ST_Intersection(f.geom, z.geom)::geography) ELSE 0 END::numeric, 1)::float8 AS clipped_area_m2,
                       ROUND(CASE WHEN GeometryType(ST_Intersection(f.geom, z.geom)) IN ('LINESTRING','MULTILINESTRING')
                             THEN ST_Length(ST_Intersection(f.geom, z.geom)::geography) ELSE 0 END::numeric, 1)::float8 AS clipped_len_m,
                       ST_AsGeoJSON(ST_Intersection(f.geom, z.geom)) AS clipped_geojson
                FROM public.mumbai_gis_features f
                JOIN public.mumbai_study_zones z ON z.zone_id = %s
                WHERE ST_Intersects(f.geom, z.geom);
            """, (zone_id,))

            for fid, osm_id, cat, sub, name, area_m2, len_m, gj_str in cur.fetchall():
                geom = json.loads(gj_str)
                feat = {
                    "type": "Feature",
                    "geometry": geom,
                    "properties": {
                        "feature_id": fid,
                        "osm_id": osm_id,
                        "category": cat,
                        "subtype": sub,
                        "name": name or (sub or cat).replace("_", " ").title(),
                        "area_m2": area_m2,
                        "length_m": len_m,
                    },
                }
                if cat == "building":
                    buildings_feats.append(feat)
                elif cat == "road":
                    if (sub or "") in footpath_subtypes:
                        footpaths_feats.append(feat)
                    else:
                        roads_feats.append(feat)
                elif cat == "open_space":
                    open_spaces_feats.append(feat)
                elif cat == "water":
                    water_feats.append(feat)

            # 2. Existing Vegetation from real 10 m ESA WorldCover inside z.geom
            cur.execute("""
                WITH z AS (SELECT geom FROM public.mumbai_study_zones WHERE zone_id = %s),
                lc AS (
                    SELECT (px).val::int AS cls, (px).geom AS geom
                    FROM z
                    JOIN public.city_rasters r
                      ON r.city = 'Mumbai' AND r.variable = 'landcover' AND ST_Intersects(r.rast, z.geom)
                    CROSS JOIN LATERAL (
                        SELECT (ST_PixelAsPolygons(ST_Clip(r.rast, z.geom, true), 1)).*
                    ) px
                    WHERE (px).val IN (10, 20, 30, 40)
                )
                SELECT
                    CASE WHEN cls = 10 THEN 'tree_canopy' ELSE 'grass_shrub' END AS veg_type,
                    ROUND(SUM(ST_Area(geom::geography))::numeric, 1)::float8 AS area_m2,
                    ST_AsGeoJSON(ST_Union(geom)) AS geom_json
                FROM lc
                GROUP BY 1;
            """, (zone_id,))
            for veg_type, veg_area, gj_str in cur.fetchall():
                existing_veg_feats.append({
                    "type": "Feature",
                    "geometry": json.loads(gj_str),
                    "properties": {
                        "veg_type": veg_type,
                        "label": "Existing Tree Cover (10 m ESA WorldCover)" if veg_type == "tree_canopy" else "Existing Grass / Shrub / Crop (10 m ESA WorldCover)",
                        "area_m2": veg_area,
                    },
                })

            # 3. Potential Open-Ground Patches (10 m WorldCover 30/40/60 minus occupied OSM features)
            cur.execute("""
                WITH z AS (SELECT geom FROM public.mumbai_study_zones WHERE zone_id = %s),
                lc AS (
                    SELECT (px).val::int AS cls, (px).geom AS geom
                    FROM z
                    JOIN public.city_rasters r
                      ON r.city = 'Mumbai' AND r.variable = 'landcover' AND ST_Intersects(r.rast, z.geom)
                    CROSS JOIN LATERAL (
                        SELECT (ST_PixelAsPolygons(ST_Clip(r.rast, z.geom, true), 1)).*
                    ) px
                    WHERE (px).val IN (30, 40, 60)
                ),
                occupied AS (
                    SELECT COALESCE(ST_Union(
                        CASE
                            WHEN f.feature_category = 'road' THEN ST_Buffer(ST_Intersection(f.geom, z.geom)::geography, 3.0)::geometry
                            WHEN f.feature_category IN ('building', 'water') THEN ST_Intersection(f.geom, z.geom)
                            WHEN f.feature_category = 'open_space' AND f.feature_subtype IN ('wood', 'forest', 'pitch') THEN ST_Intersection(f.geom, z.geom)
                            ELSE NULL
                        END
                    ), ST_GeomFromText('GEOMETRYCOLLECTION EMPTY', 4326)) AS geom
                    FROM z LEFT JOIN public.mumbai_gis_features f ON ST_Intersects(f.geom, z.geom)
                ),
                open_union AS (
                    SELECT ST_Difference(
                        COALESCE(ST_Union(geom), ST_GeomFromText('GEOMETRYCOLLECTION EMPTY', 4326)),
                        (SELECT geom FROM occupied)
                    ) AS geom
                    FROM lc
                ),
                patches AS (
                    SELECT (ST_Dump(geom)).geom AS geom FROM open_union
                )
                SELECT
                    ROW_NUMBER() OVER (ORDER BY ST_Area(p.geom::geography) DESC) AS rn,
                    ROUND(ST_Area(p.geom::geography)::numeric, 1)::float8 AS area_m2,
                    ST_Y(ST_PointOnSurface(p.geom)) AS lat,
                    ST_X(ST_PointOnSurface(p.geom)) AS lon,
                    ST_AsGeoJSON(p.geom) AS geom_json,
                    (SELECT ROUND(ST_Distance(p.geom::geography, f.geom::geography)::numeric, 1)::float8
                     FROM public.mumbai_gis_features f WHERE f.feature_category = 'building'
                     ORDER BY p.geom <-> f.geom LIMIT 1) AS near_bldg_m,
                    (SELECT ROUND(ST_Distance(p.geom::geography, f.geom::geography)::numeric, 1)::float8
                     FROM public.mumbai_gis_features f WHERE f.feature_category = 'road'
                     ORDER BY p.geom <-> f.geom LIMIT 1) AS near_road_m,
                    (SELECT ROUND(ST_Distance(p.geom::geography, f.geom::geography)::numeric, 1)::float8
                     FROM public.mumbai_gis_features f WHERE f.feature_category = 'water'
                     ORDER BY p.geom <-> f.geom LIMIT 1) AS near_water_m
                FROM patches p
                WHERE GeometryType(p.geom) IN ('POLYGON', 'MULTIPOLYGON')
                  AND ST_Area(p.geom::geography) >= 120
                ORDER BY area_m2 DESC
                LIMIT 8;
            """, (zone_id,))

            patch_rows = cur.fetchall()

    raster = zone["raster_metrics"]
    osm = zone["osm_metrics"]
    surr = zone["surroundings"]
    wc = raster["worldcover_pct"]
    existing_veg_pct = round((wc["tree_cover"] or 0) + (wc["shrub_grassland"] or 0) + (wc["cropland"] or 0), 1)
    water_pct = max((wc["water"] or 0) + (wc["wetland"] or 0), osm["water_feature_pct"] or 0)
    is_water_zone = water_pct >= 40.0

    opp_idx = 1
    if not is_water_zone:
        for rn, raw_area_m2, lat, lon, gj_str, near_bldg_m, near_road_m, near_water_m in patch_rows:
            patch_geom = json.loads(gj_str)
            usable_m2 = round(raw_area_m2 * USABLE_LAYOUT_FACTOR, 1)
            if usable_m2 < 80:
                continue

            is_high = usable_m2 >= 1500 and (near_bldg_m is None or near_bldg_m >= 5.0)
            suit = "High" if is_high else "Moderate"
            species = _species_list_for_opportunity("open_ground", usable_m2, near_bldg_m, near_water_m)
            default_sp = species[0]
            max_trees = int(usable_m2 // default_sp["spacing_m2"])

            if max_trees <= 0:
                continue

            potential_area_feats.append({
                "type": "Feature",
                "geometry": patch_geom,
                "properties": {
                    "opportunity_id": f"{zone_id}_OPP_{opp_idx:02d}",
                    "raw_area_m2": raw_area_m2,
                    "usable_area_m2": usable_m2,
                    "suitability_level": suit,
                },
            })

            bldg_txt = f"nearest building ~{near_bldg_m:.0f} m" if near_bldg_m is not None else "no nearby mapped buildings"
            road_txt = f"nearest road ~{near_road_m:.0f} m" if near_road_m is not None else "no nearby mapped roads"
            reason = (
                f"Contiguous open/grass/bare patch (~{raw_area_m2:,.0f} m² mapped; ~{usable_m2:,.0f} m² usable after 30% setback allowance) "
                f"outside mapped buildings, roads, and water. Context: {bldg_txt}, {road_txt}, LST {raster['lst_mean_c']}°C, NDVI {raster['ndvi_mean']}."
            )

            opportunities.append({
                "opportunity_id": f"{zone_id}_OPP_{opp_idx:02d}",
                "label": f"Open Ground Patch #{rn}",
                "opportunity_type": "open_ground",
                "suitability_level": suit,
                "recommended_type": "Direct Tree Plantation",
                "raw_area_m2": raw_area_m2,
                "available_area_m2": usable_m2,
                "max_tree_capacity": max_trees,
                "coordinates": [round(lon, 6), round(lat, 6)],
                "nearest_building_m": near_bldg_m,
                "nearest_road_m": near_road_m,
                "nearest_water_m": near_water_m,
                "existing_vegetation_pct": existing_veg_pct,
                "explanation": reason,
                "verification_required": "Field verification required: parcel ownership, municipal/institutional permission, soil depth (≥1.2 m), and underground utility clearance.",
                "recommended_species": species,
                "geometry": patch_geom,
            })
            opp_idx += 1

    # Add up to 2 Roadside / Footpath space-constrained opportunities (shrubs / planters, NOT large trees)
    if not is_water_zone and ((raster["lst_mean_c"] or 0) >= 37.5 or (raster["ndvi_mean"] or 0.5) < 0.35):
        road_candidates = sorted(
            roads_feats + footpaths_feats,
            key=lambda f: f["properties"]["length_m"],
            reverse=True,
        )[:2]
        for rfeat in road_candidates:
            rlen = rfeat["properties"]["length_m"]
            if rlen < 40:
                continue
            geom_obj = shape(rfeat["geometry"])
            mid = geom_obj.interpolate(0.5, normalized=True)
            species = _species_list_for_opportunity("roadside", 0, surr.get("nearest_building_m"), surr.get("nearest_water_m"))
            # 1 shrub/planter unit every ~4 m along one verge
            max_units = max(1, min(60, int(rlen // 4.0)))
            rname = rfeat["properties"]["name"]
            is_foot = rfeat["properties"]["subtype"] in footpath_subtypes
            opportunities.append({
                "opportunity_id": f"{zone_id}_OPP_{opp_idx:02d}",
                "label": f"Roadside Corridor: {rname}" if not is_foot else f"Footpath Margin: {rname}",
                "opportunity_type": "roadside",
                "suitability_level": "Moderate",
                "recommended_type": "Roadside Shrubs / Planters (Large Trees Excluded)",
                "raw_area_m2": 0.0,
                "available_area_m2": round(max_units * 3.5, 1),
                "max_tree_capacity": max_units,
                "coordinates": [round(mid.x, 6), round(mid.y, 6)],
                "nearest_building_m": surr.get("nearest_building_m"),
                "nearest_road_m": 0.0,
                "nearest_water_m": surr.get("nearest_water_m"),
                "existing_vegetation_pct": existing_veg_pct,
                "explanation": (
                    f"Mapped corridor ({rlen:.0f} m {rfeat['properties']['subtype']}) in a {raster['lst_mean_c']}°C zone. "
                    f"Large canopy trees are NOT recommended due to narrow verge space, root/pavement interference, and utility risks; "
                    f"compact shrubs or planter boxes are suggested instead."
                ),
                "verification_required": "Verify ≥1.5 m clear pedestrian footpath, underground cables/pipes, traffic sightlines, and BMC approval.",
                "recommended_species": species,
                "geometry": rfeat["geometry"],
            })
            opp_idx += 1

    # Add up to 2 Building-Integrated alternatives where ground space is limited
    if not is_water_zone and (sum(p["properties"]["usable_area_m2"] for p in potential_area_feats) < 1200 or (wc["built_up"] or 0) >= 35):
        bldg_candidates = sorted(
            [b for b in buildings_feats if (b["properties"]["area_m2"] or 0) >= 250],
            key=lambda f: f["properties"]["area_m2"],
            reverse=True,
        )[:2]
        for bfeat in bldg_candidates:
            barea = bfeat["properties"]["area_m2"]
            geom_obj = shape(bfeat["geometry"])
            pt = geom_obj.representative_point()
            species = _species_list_for_opportunity("building_alternative", 0, 0, surr.get("nearest_water_m"))
            # Assume up to 20% of footprint could host modular planters (~1 m²/unit, capped at 100 units)
            max_units = max(5, min(100, int((barea * 0.20) // 1.0)))
            bname = bfeat["properties"]["name"]
            opportunities.append({
                "opportunity_id": f"{zone_id}_OPP_{opp_idx:02d}",
                "label": f"Building Alternative: {bname} ({barea:.0f} m²)",
                "opportunity_type": "building_alternative",
                "suitability_level": "Moderate",
                "recommended_type": "Rooftop / Vertical Garden Alternative",
                "raw_area_m2": 0.0,
                "available_area_m2": round(barea * 0.20, 1),
                "max_tree_capacity": max_units,
                "coordinates": [round(pt.x, 6), round(pt.y, 6)],
                "nearest_building_m": 0.0,
                "nearest_road_m": surr.get("nearest_road_m"),
                "nearest_water_m": surr.get("nearest_water_m"),
                "existing_vegetation_pct": existing_veg_pct,
                "explanation": (
                    f"Ground space around this {barea:.0f} m² building is built-up/occupied. Direct tree plantation is not feasible; "
                    f"preliminary rooftop planters or vertical facade greenery can provide localized cooling."
                ),
                "verification_required": "Structural roof load capacity, waterproofing, access, and owner/society permission are NOT verified.",
                "recommended_species": species,
                "geometry": bfeat["geometry"],
            })
            opp_idx += 1

    # Explicit data limitations for this specific square
    limitations = [
        "Provisional 250 m × 250 m study cell — not an official BMC administrative boundary.",
        "Underground utilities, soil depth, land ownership, and planting permissions are not available in project datasets.",
        "Satellite raster acquisition dates are not stored in the PostGIS database.",
    ]
    if len(footpaths_feats) == 0:
        limitations.append("No dedicated OSM footpaths (footway/pedestrian) are mapped inside this square.")
    if len(buildings_feats) == 0:
        limitations.append("No OSM building footprints are mapped inside this square.")

    opportunities_fc = _fc([
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": opp["coordinates"]},
            "properties": {k: v for k, v in opp.items() if k not in ("geometry", "recommended_species")},
        }
        for opp in opportunities
    ])

    return {
        "zone": zone,
        "layers": {
            "boundary": boundary_fc,
            "buildings": _fc(buildings_feats),
            "roads": _fc(roads_feats),
            "footpaths": _fc(footpaths_feats),
            "open_spaces": _fc(open_spaces_feats),
            "water": _fc(water_feats),
            "existing_vegetation": _fc(existing_veg_feats),
            "potential_areas": _fc(potential_area_feats),
        },
        "opportunities": opportunities,
        "opportunities_geojson": opportunities_fc,
        "data_limitations": limitations,
    }


def _generate_deterministic_placements(
    opp: Dict[str, Any],
    species: Dict[str, Any],
    count: int,
    zone_geom_wgs: Polygon,
) -> List[Point]:
    """Generate deterministic, non-overlapping points strictly inside the real opportunity geometry."""
    geom_wgs = shape(opp["geometry"])
    geom_utm = shapely_transform(_TO_UTM, geom_wgs)
    step = math.sqrt(max(1.0, species["spacing_m2"]))

    points_wgs: List[Point] = []
    if opp["opportunity_type"] in ("open_ground", "building_alternative") and geom_utm.geom_type in ("Polygon", "MultiPolygon"):
        # Slight inward margin for open ground so canopy stays clear of boundary edges
        inner = geom_utm.buffer(-1.5) if opp["opportunity_type"] == "open_ground" else geom_utm.buffer(-1.0)
        target_poly = inner if (not inner.is_empty and inner.area >= species["spacing_m2"]) else geom_utm
        minx, miny, maxx, maxy = target_poly.bounds
        x = minx + step * 0.5
        while x <= maxx and len(points_wgs) < count:
            y = miny + step * 0.5
            while y <= maxy and len(points_wgs) < count:
                pt = Point(x, y)
                if target_poly.contains(pt):
                    points_wgs.append(shapely_transform(_TO_WGS, pt))
                y += step
            x += step

        # Fallback if irregular thin polygon missed regular lattice nodes
        if len(points_wgs) < count and geom_utm.area > 0:
            fine_step = max(1.5, step * 0.6)
            x = minx + fine_step * 0.5
            while x <= maxx and len(points_wgs) < count:
                y = miny + fine_step * 0.5
                while y <= maxy and len(points_wgs) < count:
                    pt = Point(x, y)
                    if geom_utm.contains(pt):
                        pw = shapely_transform(_TO_WGS, pt)
                        if all(shapely_transform(_TO_UTM, prev).distance(pt) >= step * 0.75 for prev in points_wgs):
                            points_wgs.append(pw)
                    y += fine_step
                x += fine_step

        if not points_wgs:
            rp = geom_utm.representative_point()
            points_wgs.append(shapely_transform(_TO_WGS, rp))
    else:
        # Roadside / footpath corridor: evenly space along clipped geometry
        line_utm = geom_utm
        if line_utm.length > 0:
            for i in range(count):
                frac = (i + 0.5) / count
                pt = line_utm.interpolate(frac, normalized=True)
                points_wgs.append(shapely_transform(_TO_WGS, pt))
        else:
            rp = geom_utm.representative_point()
            points_wgs.append(shapely_transform(_TO_WGS, rp))

    return points_wgs[:count]


def simulate_zone_plantation(
    zone_id: str,
    opportunity_id: str,
    species_id: str,
    tree_count: int,
) -> Dict[str, Any]:
    """
    Simulate placing `tree_count` units of `species_id` inside `opportunity_id`
    belonging to `zone_id`. Rejects quantities exceeding available capacity.
    """
    if tree_count < 1:
        raise ValueError("Tree quantity must be at least 1.")

    ws = get_zone_workspace(zone_id)
    if not ws:
        raise LookupError(f"Zone '{zone_id}' not found.")

    opp = next((o for o in ws["opportunities"] if o["opportunity_id"] == opportunity_id), None)
    if not opp:
        raise ValueError(f"Opportunity '{opportunity_id}' not found in zone '{zone_id}'.")

    species = next((s for s in opp["recommended_species"] if s["species_id"] == species_id), None)
    if not species:
        raise ValueError(f"Species '{species_id}' is not recommended for '{opp['label']}'.")

    # Compute exact capacity for the chosen species spacing
    if opp["opportunity_type"] == "open_ground":
        max_cap = int(opp["available_area_m2"] // species["spacing_m2"])
    else:
        max_cap = opp["max_tree_capacity"]

    if max_cap <= 0:
        raise ValueError(f"Selected space cannot support {species['common_name']} at {species['spacing_m2']} m² spacing.")

    if tree_count > max_cap:
        raise ValueError(
            f"Requested {tree_count} units exceeds estimated capacity ({max_cap}) for {species['common_name']} "
            f"in {opp['label']} ({opp['available_area_m2']:,.0f} m² usable at {species['spacing_m2']} m² spacing)."
        )

    zone_geom_wgs = shape(ws["zone"]["geometry"])
    placed_pts_wgs = _generate_deterministic_placements(opp, species, tree_count, zone_geom_wgs)
    actual_placed = len(placed_pts_wgs)

    # Build canopy circles clipped inside zone boundary
    zone_utm = shapely_transform(_TO_UTM, zone_geom_wgs)
    canopy_r = species["canopy_radius_m"]
    canopy_circles_utm = [shapely_transform(_TO_UTM, pt).buffer(canopy_r) for pt in placed_pts_wgs]
    canopy_union_utm = unary_union(canopy_circles_utm).intersection(zone_utm) if canopy_circles_utm else None
    proposed_canopy_m2 = round(float(canopy_union_utm.area), 1) if canopy_union_utm is not None else 0.0

    geojson_features: List[Dict[str, Any]] = []
    for idx, (pt, circ_utm) in enumerate(zip(placed_pts_wgs, canopy_circles_utm), start=1):
        circ_wgs = shapely_transform(_TO_WGS, circ_utm.intersection(zone_utm))
        geojson_features.append({
            "type": "Feature",
            "geometry": mapping(circ_wgs),
            "properties": {
                "feature_type": "canopy_circle",
                "tree_index": idx,
                "species": species["common_name"],
            },
        })
        geojson_features.append({
            "type": "Feature",
            "geometry": mapping(pt),
            "properties": {
                "feature_type": "tree_point",
                "tree_index": idx,
                "species": species["common_name"],
            },
        })

    # Cost Estimation
    rates = COST_RATES[species["cost_profile"]]
    sapling_cost = rates["sapling_inr"] * actual_placed
    labour_cost = rates["planting_labour_inr"] * actual_placed
    soil_cost = rates["soil_prep_inr"] * actual_placed
    init_maint = rates["initial_maintenance_inr"] * actual_placed
    year1_total = sapling_cost + labour_cost + soil_cost + init_maint
    recurring_annual = rates["recurring_annual_inr"] * actual_placed
    three_year_total = year1_total + (recurring_annual * 2)

    # Environmental Benefits & Before/After
    zone_area_m2 = float(ws["zone"]["area_km2"] or 0.0625) * 1_000_000.0
    wc = ws["zone"]["raster_metrics"]["worldcover_pct"]
    existing_tree_pct = round(float(wc["tree_cover"] or 0.0), 2)
    existing_green_pct = round(float((wc["tree_cover"] or 0.0) + (wc["shrub_grassland"] or 0.0) + (wc["cropland"] or 0.0)), 2)
    additional_canopy_pct = round((proposed_canopy_m2 / zone_area_m2) * 100.0, 2)
    after_green_pct = round(min(100.0, existing_green_pct + additional_canopy_pct), 2)
    after_tree_pct = round(min(100.0, existing_tree_pct + additional_canopy_pct), 2)

    # Exploratory cooling sensitivity: only shown as non-guaranteed literature sensitivity range (~0.03–0.05°C per +1% canopy)
    temp_low = round(additional_canopy_pct * 0.03, 2)
    temp_high = round(additional_canopy_pct * 0.05, 2)

    area_required_m2 = round(actual_placed * species["spacing_m2"], 1)

    return {
        "is_simulation": True,
        "simulation_notice": "Simulation output only — represents proposed placements and estimated mature canopy, not completed plantation or guaranteed future cooling.",
        "zone_id": zone_id,
        "opportunity_id": opportunity_id,
        "opportunity_label": opp["label"],
        "species": species,
        "trees_requested": tree_count,
        "trees_placed": actual_placed,
        "max_capacity_for_species": max_cap,
        "area_required_m2": area_required_m2,
        "available_area_m2": opp["available_area_m2"],
        "remaining_area_m2": round(max(0.0, opp["available_area_m2"] - area_required_m2), 1),
        "before_after": {
            "existing_tree_pct": existing_tree_pct,
            "existing_green_pct": existing_green_pct,
            "proposed_canopy_area_m2": proposed_canopy_m2,
            "proposed_additional_green_pct": additional_canopy_pct,
            "after_tree_pct": after_tree_pct,
            "after_green_pct": after_green_pct,
            "shade_benefit_m2": proposed_canopy_m2,
            "estimated_cooling_range_c": [temp_low, temp_high] if additional_canopy_pct > 0 else [0.0, 0.0],
            "temperature_note": (
                f"Exploratory sensitivity range (-{temp_low:.2f}°C to -{temp_high:.2f}°C at mature canopy, assuming ~0.03–0.05°C "
                f"per +1% canopy cover) — NOT a guaranteed or measured site-level temperature reduction."
            ),
        },
        "cost_estimation": {
            "currency": "INR",
            "cost_per_sapling_inr": rates["sapling_inr"],
            "total_sapling_cost_inr": sapling_cost,
            "planting_and_labour_cost_inr": labour_cost,
            "soil_preparation_cost_inr": soil_cost,
            "initial_maintenance_cost_inr": init_maint,
            "year_1_total_inr": year1_total,
            "recurring_annual_maintenance_inr": recurring_annual,
            "total_estimated_3yr_budget_inr": three_year_total,
            "rate_source": COST_RATE_SOURCE,
            "reference_date": "December 2026 (planning benchmark)",
            "assumptions": rates["assumptions"],
        },
        "proposed_trees_geojson": _fc(geojson_features),
    }
