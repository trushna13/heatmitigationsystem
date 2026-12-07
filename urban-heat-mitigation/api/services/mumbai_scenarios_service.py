"""
Mumbai Scenarios Service — Powai Tree Plantation & Alternative Greenery System.

Reads ONLY from the dedicated Powai PostGIS tables:
  - public.mumbai_study_zones
  - public.mumbai_gis_features
  - public.mumbai_plantation_candidates
  - public.mumbai_recommendation_scores

Does NOT modify or depend on any existing 20-city synthetic files,
database schemas, or unrelated project calculations.
"""

import json
import logging
import math
from typing import Any, Dict, List, Optional

from api.services.database_service import get_db_connection

logger = logging.getLogger("heatshield.mumbai_scenarios")

TREE_SPACING_M2 = 25.0  # Conservative ~5m x 5m urban tree spacing assumption
USABLE_LAYOUT_FACTOR = 0.70  # 30% allowance for paths, setbacks & micro-obstacles

DATA_DISCLAIMER = (
    "Provisional 250 m × 250 m micro-grid zones are GIS-generated for study purposes and are NOT official BMC/ward boundaries. "
    "Usable planting area is an estimate from 10 m ESA WorldCover open/grass/bare land (×70% setback factor) and OSM features, NOT surveyed vacant land. "
    "Raster acquisition dates are unavailable in the database. Legal land availability, underground utilities, soil depth, and structural/municipal permissions require on-site verification."
)

# In-memory cache for expensive spatial surroundings/planner enrichment (immutable DB tables)
_SURROUNDINGS_CACHE: Optional[Dict[str, Dict[str, Any]]] = None


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _load_surroundings_cache() -> Dict[str, Dict[str, Any]]:
    """Compute real PostGIS KNN distances & nearby OSM open-space names for all 361 zones once."""
    global _SURROUNDINGS_CACHE
    if _SURROUNDINGS_CACHE is not None:
        return _SURROUNDINGS_CACHE

    query = """
        SELECT
            z.zone_id,
            r.nearest_road_m,
            r.nearest_road_label,
            b.nearest_building_m,
            w.nearest_water_m,
            w.nearest_water_label,
            COALESCE(o.nearby_open_names, ARRAY[]::text[]) AS nearby_open_names,
            COALESCE(o.plantable_osm_m2, 0)::float8 AS plantable_osm_m2
        FROM public.mumbai_study_zones z
        LEFT JOIN LATERAL (
            SELECT
                ROUND(ST_Distance(ST_Centroid(z.geom)::geography, f.geom::geography)::numeric, 1)::float8 AS nearest_road_m,
                COALESCE(f.name, INITCAP(REPLACE(f.feature_subtype, '_', ' '))) AS nearest_road_label
            FROM public.mumbai_gis_features f
            WHERE f.feature_category = 'road'
            ORDER BY ST_Centroid(z.geom) <-> f.geom
            LIMIT 1
        ) r ON TRUE
        LEFT JOIN LATERAL (
            SELECT
                ROUND(ST_Distance(ST_Centroid(z.geom)::geography, f.geom::geography)::numeric, 1)::float8 AS nearest_building_m
            FROM public.mumbai_gis_features f
            WHERE f.feature_category = 'building'
            ORDER BY ST_Centroid(z.geom) <-> f.geom
            LIMIT 1
        ) b ON TRUE
        LEFT JOIN LATERAL (
            SELECT
                ROUND(ST_Distance(ST_Centroid(z.geom)::geography, f.geom::geography)::numeric, 1)::float8 AS nearest_water_m,
                COALESCE(f.name, INITCAP(REPLACE(f.feature_subtype, '_', ' '))) AS nearest_water_label
            FROM public.mumbai_gis_features f
            WHERE f.feature_category = 'water'
            ORDER BY ST_Centroid(z.geom) <-> f.geom
            LIMIT 1
        ) w ON TRUE
        LEFT JOIN LATERAL (
            SELECT
                ARRAY_AGG(DISTINCT COALESCE(f.name, INITCAP(REPLACE(f.feature_subtype, '_', ' '))))
                    FILTER (WHERE f.feature_subtype NOT IN ('wood', 'forest')) AS nearby_open_names,
                SUM(
                    CASE
                        WHEN GeometryType(f.geom) IN ('POLYGON', 'MULTIPOLYGON')
                             AND f.feature_subtype IN ('park', 'garden', 'grass', 'grassland', 'scrub', 'recreation_ground', 'dog_park')
                        THEN ST_Area(ST_Intersection(f.geom, z.geom)::geography)
                        ELSE 0
                    END
                ) AS plantable_osm_m2
            FROM public.mumbai_gis_features f
            WHERE f.feature_category = 'open_space'
              AND ST_DWithin(z.geom, f.geom, 0.0014)
        ) o ON TRUE;
    """
    cache: Dict[str, Dict[str, Any]] = {}
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query)
            for row in cur.fetchall():
                cache[row[0]] = {
                    "nearest_road_m": row[1],
                    "nearest_road_label": row[2],
                    "nearest_building_m": row[3],
                    "nearest_water_m": row[4],
                    "nearest_water_label": row[5],
                    "nearby_open_spaces": [n for n in (row[6] or []) if n][:5],
                    "plantable_osm_m2": round(float(row[7] or 0.0), 1),
                }
    _SURROUNDINGS_CACHE = cache
    return cache


def _derive_planner_assessment(
    zone_area_m2: float,
    lst_mean: Optional[float],
    ndvi_mean: Optional[float],
    ndbi_mean: Optional[float],
    wc_tree_pct: float,
    wc_shrub_grass_pct: float,
    wc_cropland_pct: float,
    wc_bare_pct: float,
    wc_built_up_pct: float,
    wc_water_pct: float,
    wc_wetland_pct: float,
    building_count: int,
    building_footprint_pct: float,
    road_count: int,
    road_length_m: float,
    open_space_pct: float,
    water_feature_pct: float,
    surroundings: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Compute honest usable area estimate, High/Moderate/Low suitability,
    tree capacity, plain-language explanation, and site-appropriate species.
    """
    wc_open_pct = (wc_shrub_grass_pct or 0.0) + (wc_cropland_pct or 0.0) + (wc_bare_pct or 0.0)
    water_pct = max((wc_water_pct or 0.0) + (wc_wetland_pct or 0.0), water_feature_pct or 0.0)
    nearest_road_m = surroundings.get("nearest_road_m")
    nearest_bldg_m = surroundings.get("nearest_building_m")
    nearest_water_m = surroundings.get("nearest_water_m")

    raw_open_m2 = (wc_open_pct / 100.0) * zone_area_m2
    estimated_usable_m2 = round(raw_open_m2 * USABLE_LAYOUT_FACTOR)

    is_water_restricted = water_pct >= 40.0
    is_closed_canopy = (wc_tree_pct or 0.0) >= 75.0 and estimated_usable_m2 < 400

    # Determine High / Moderate / Low suitability
    if is_water_restricted:
        suitability_level = "Low"
        estimated_usable_m2 = 0
        max_trees = 0
        direct_feasible = False
        planner_category = "restricted_water"
        area_note = "Water body / wetland dominated (Powai / Vihar Lake or marsh)"
    elif is_closed_canopy:
        suitability_level = "Low"
        estimated_usable_m2 = 0
        max_trees = 0
        direct_feasible = False
        planner_category = "existing_canopy"
        area_note = f"Already densely tree-covered ({wc_tree_pct:.1f}% tree canopy)"
    elif estimated_usable_m2 >= 2000 and (building_footprint_pct or 0.0) < 25.0:
        suitability_level = "High"
        max_trees = int(estimated_usable_m2 // TREE_SPACING_M2)
        direct_feasible = True
        planner_category = "open_ground_large"
        area_note = (
            f"Estimated from {wc_open_pct:.1f}% 10 m WorldCover grass/cropland/bare area "
            f"× 70% setback/path factor (field verification required)"
        )
    elif estimated_usable_m2 >= 300:
        suitability_level = "Moderate"
        max_trees = int(estimated_usable_m2 // TREE_SPACING_M2)
        direct_feasible = True
        planner_category = "open_ground_moderate"
        area_note = (
            f"Estimated from {wc_open_pct:.1f}% 10 m WorldCover open ground × 70% setback factor; "
            f"limited by surrounding built-up/canopy"
        )
    elif ((building_count or 0) >= 2 or (road_count or 0) >= 2) and (
        (lst_mean or 0.0) >= 37.5 or (ndvi_mean is not None and ndvi_mean < 0.35)
    ):
        suitability_level = "Moderate"
        estimated_usable_m2 = 0
        max_trees = 0
        direct_feasible = False
        planner_category = (
            "constrained_building"
            if (building_footprint_pct or 0.0) >= 15.0 or (wc_built_up_pct or 0.0) >= 40.0
            else "constrained_roadside"
        )
        area_note = "Insufficient open soil (< 300 m²); only space-constrained alternatives apply"
    else:
        suitability_level = "Low"
        estimated_usable_m2 = 0
        max_trees = 0
        direct_feasible = False
        planner_category = "occupied_unsuitable"
        area_note = "Occupied built-up land or insufficient mapped open ground"

    # Build plain-language reasons ("Why is this location suitable or unsuitable?")
    reasons: List[str] = []
    if is_water_restricted:
        reasons.append(f"Water / wetland covers ~{water_pct:.1f}% of this zone, making terrestrial plantation unsuitable.")
    elif is_closed_canopy:
        reasons.append(f"Zone already has {wc_tree_pct:.1f}% existing tree canopy (NDVI {ndvi_mean:.2f}), so clearing or dense underplanting is unnecessary.")
    else:
        if estimated_usable_m2 >= 2000:
            reasons.append(f"Estimated ~{estimated_usable_m2:,} m² of un-treed open/grass/bare ground detected in 10 m satellite land cover.")
        elif estimated_usable_m2 >= 300:
            reasons.append(f"Moderate un-treed open space (~{estimated_usable_m2:,} m²), suitable only for small clusters or compact trees.")
        else:
            reasons.append(f"Very limited open ground (< 300 m² un-treed non-built land); built-up surface covers ~{wc_built_up_pct:.1f}%.")

    if building_count > 0:
        bdist = f"nearest building ~{nearest_bldg_m:.0f} m from zone center" if nearest_bldg_m is not None else f"{building_count} buildings mapped"
        if (building_footprint_pct or 0.0) >= 20.0:
            reasons.append(f"Dense surrounding buildings ({building_count} footprints, {building_footprint_pct:.1f}% coverage; {bdist}) restrict large tree roots and crowns.")
        else:
            reasons.append(f"Moderate/low building footprint ({building_count} footprints, {building_footprint_pct:.1f}%; {bdist}) — maintain ≥3–4 m structural setback.")

    if road_count > 0:
        rdist = f"nearest road ~{nearest_road_m:.0f} m ({surroundings.get('nearest_road_label', 'Road')})" if nearest_road_m is not None else f"{road_length_m:.0f} m roads"
        reasons.append(f"Close to mapped road network ({road_length_m:.0f} m total; {rdist}) — check underground utilities and traffic sightlines.")

    if lst_mean is not None:
        if lst_mean >= 41.0:
            reasons.append(f"High surface temperature ({lst_mean:.1f}°C LST) increases cooling priority for vegetation.")
        elif lst_mean >= 38.0:
            reasons.append(f"Elevated surface temperature ({lst_mean:.1f}°C LST) benefits from shade cooling.")
        else:
            reasons.append(f"Relatively moderate surface temperature ({lst_mean:.1f}°C LST).")

    if ndvi_mean is not None and not is_water_restricted:
        if ndvi_mean < 0.25:
            reasons.append(f"Low existing vegetation density (NDVI {ndvi_mean:.2f}) indicates a strong canopy deficit.")
        elif ndvi_mean < 0.38:
            reasons.append(f"Moderate existing vegetation (NDVI {ndvi_mean:.2f}) leaves room for targeted shade planting.")

    if nearest_water_m is not None and nearest_water_m <= 250 and not is_water_restricted:
        reasons.append(f"Close to mapped water feature ({surroundings.get('nearest_water_label', 'Water')}, ~{nearest_water_m:.0f} m) — favour moisture-tolerant native buffer species and avoid waterlogging.")

    # Site-appropriate species recommendations (Section 7)
    species_bundle = _recommend_species_for_site(
        planner_category=planner_category,
        nearest_water_m=nearest_water_m,
        building_footprint_pct=building_footprint_pct,
        road_length_m=road_length_m,
    )

    return {
        "estimated_available_area_m2": estimated_usable_m2,
        "available_area_note": area_note,
        "suitability_level": suitability_level,
        "direct_plantation_feasible": direct_feasible,
        "max_tree_capacity": max_trees,
        "tree_spacing_assumption": "25 m² per tree (approx. 5 m × 5 m spacing)",
        "planner_category": planner_category,
        "reasons": reasons,
        "species_recommendations": species_bundle,
    }


def _recommend_species_for_site(
    planner_category: str,
    nearest_water_m: Optional[float],
    building_footprint_pct: float,
    road_length_m: float,
) -> Dict[str, Any]:
    """
    Deterministic, site-aware Mumbai/Konkan native & locally suited species guidance.
    Explicitly avoids large trees in narrow roadsides or near dense buildings.
    """
    horticulture_note = (
        "Preliminary Mumbai tropical-climate shortlist — verify local soil depth, drainage, "
        "underground utilities, and BMC Garden Dept / property permissions before planting."
    )

    if planner_category == "open_ground_large":
        species = [
            {
                "common_name": "Neem",
                "scientific_name": "Azadirachta indica",
                "type": "Medium–Large Shade Tree",
                "mature_size": "12–18 m height · 8–12 m canopy spread",
                "root_considerations": "Deep taproot system; keep ≥4–5 m clear of boundary walls and drains.",
                "water_needs": "Moderate during first 2 dry seasons; drought-hardy once established.",
                "maintenance_level": "Low",
                "why_suitable": "High heat tolerance, dense cooling shade, and hardy in Mumbai open plots.",
            },
            {
                "common_name": "Karanj / Indian Beech",
                "scientific_name": "Pongamia pinnata",
                "type": "Medium–Large Native Shade Tree",
                "mature_size": "10–15 m height · 8–10 m canopy spread",
                "root_considerations": "Spreading roots; plant in open soil ≥4 m from paved roads and foundations.",
                "water_needs": "Moderate; tolerates coastal humidity and monsoon waterlogging well.",
                "maintenance_level": "Low",
                "why_suitable": "Native to coastal Maharashtra; resilient to urban heat and heavy monsoon rain.",
            },
            {
                "common_name": "Tamhan / Pride of India",
                "scientific_name": "Lagerstroemia speciosa",
                "type": "Medium Flowering Shade Tree",
                "mature_size": "8–12 m height · 6–9 m canopy spread",
                "root_considerations": "Moderate non-aggressive roots when given open soil pit (≥1.2 m depth).",
                "water_needs": "Moderate; thrives in humid tropical monsoon conditions.",
                "maintenance_level": "Moderate",
                "why_suitable": "Maharashtra state tree suited to Powai's humid climate and open park spaces.",
            },
        ]
        if nearest_water_m is not None and nearest_water_m <= 250:
            species.append({
                "common_name": "Arjun",
                "scientific_name": "Terminalia arjuna",
                "type": "Riparian Shade Tree",
                "mature_size": "15–20 m height · 10–14 m canopy spread",
                "root_considerations": "Extensive moisture-seeking roots; keep ≥8 m from paved structures.",
                "water_needs": "Moderate–High (well suited near Powai/Vihar Lake moist soils).",
                "maintenance_level": "Low",
                "why_suitable": "Thrives along lakeside buffers and stabilizes moist soils.",
            })
        return {
            "planting_mode": "Direct Ground Tree Plantation (Open Space)",
            "species": species,
            "alternative_note": None,
            "verification_note": horticulture_note,
        }

    if planner_category == "open_ground_moderate":
        species = [
            {
                "common_name": "Bakul",
                "scientific_name": "Mimusops elengi",
                "type": "Compact Evergreen Shade Tree",
                "mature_size": "6–10 m height · 5–7 m compact dense crown",
                "root_considerations": "Compact root zone suitable for moderate plots with ≥3 m setback from buildings.",
                "water_needs": "Moderate; benefits from summer watering in years 1–2.",
                "maintenance_level": "Moderate",
                "why_suitable": "Dense compact evergreen crown provides localized shade without overgrowing moderate spaces.",
            },
            {
                "common_name": "Sita Ashok",
                "scientific_name": "Saraca asoca",
                "type": "Small–Medium Native Evergreen Tree",
                "mature_size": "6–9 m height · 4–6 m canopy spread",
                "root_considerations": "Non-aggressive roots; appropriate near courtyards and institutional setbacks.",
                "water_needs": "Moderate; prefers well-drained, slightly moist loamy soil.",
                "maintenance_level": "Moderate",
                "why_suitable": "Compact footprint suited to residential/campus open pockets.",
            },
            {
                "common_name": "Kanchan / Purple Orchid Tree",
                "scientific_name": "Bauhinia purpurea",
                "type": "Small Ornamental Tree",
                "mature_size": "5–8 m height · 4–6 m canopy spread",
                "root_considerations": "Lighter root spread; maintains clearance from adjacent roads and utilities.",
                "water_needs": "Low–Moderate once established.",
                "maintenance_level": "Moderate",
                "why_suitable": "Fits constrained open patches where large shade trees would overcrowd buildings.",
            },
        ]
        return {
            "planting_mode": "Direct Ground Plantation (Compact / Medium Trees Only)",
            "species": species,
            "alternative_note": "Large spreading trees excluded due to moderate space / nearby infrastructure.",
            "verification_note": horticulture_note,
        }

    if planner_category == "constrained_roadside":
        species = [
            {
                "common_name": "Yellow Bells (Roadside Shrub/Planter)",
                "scientific_name": "Tecoma stans",
                "type": "Compact Shrub / Small Multi-Stem",
                "mature_size": "2–4 m height · 1.5–2.5 m spread",
                "root_considerations": "Shallow non-destructive roots suitable for wide planters or road verges.",
                "water_needs": "Low–Moderate; heat and pollution tolerant.",
                "maintenance_level": "Low",
                "why_suitable": "Provides roadside cooling without obstructing sightlines or damaging pavements.",
            },
            {
                "common_name": "Bougainvillea (Median / Planter)",
                "scientific_name": "Bougainvillea spectabilis",
                "type": "Hardy Hedge / Median Shrub",
                "mature_size": "1.5–3 m height (pruned)",
                "root_considerations": "Container-friendly; safe where underground cables prevent deep pits.",
                "water_needs": "Low; thrives in reflected asphalt heat.",
                "maintenance_level": "Moderate (periodic pruning for sightlines)",
                "why_suitable": "Survives high radiant road heat with minimal soil volume.",
            },
            {
                "common_name": "Hibiscus (Road-Edge Buffer)",
                "scientific_name": "Hibiscus rosa-sinensis",
                "type": "Compact Flowering Shrub",
                "mature_size": "1.5–3 m height · 1.5–2 m spread",
                "root_considerations": "Shallow fibrous root system; suitable for pocket beds ≥1 m wide.",
                "water_needs": "Moderate.",
                "maintenance_level": "Moderate",
                "why_suitable": "Compact foliage for pedestrian-edge greening where canopy trees cannot fit.",
            },
        ]
        return {
            "planting_mode": "Roadside Planters / Shrub Buffers (Large Trees Excluded)",
            "species": species,
            "alternative_note": (
                f"Direct large-tree plantation is NOT recommended here due to insufficient ground space along mapped roads "
                f"({road_length_m:.0f} m). Consider roadside planters or shrubs only where ≥1.5 m pedestrian clearance exists."
            ),
            "verification_note": "Field verification required: footpath width, traffic sightlines, underground utilities, and BMC/Traffic approval.",
        }

    if planner_category == "constrained_building":
        species = [
            {
                "common_name": "Bougainvillea / Curtain Creeper (Facade)",
                "scientific_name": "Bougainvillea / Vernonia elaeagnifolia",
                "type": "Vertical Facade Climber (Trellis/Planter)",
                "mature_size": "3–6 m vertical cover on facade/trellis",
                "root_considerations": "Grown in isolated planter troughs; zero ground soil required.",
                "water_needs": "Low–Moderate via drip line.",
                "maintenance_level": "Moderate",
                "why_suitable": "Shades sun-exposed west/south building walls where ground space is occupied.",
            },
            {
                "common_name": "Portulaca / Vetiver / Sedum Mix (Rooftop)",
                "scientific_name": "Portulaca grandiflora / Chrysopogon zizanioides",
                "type": "Lightweight Rooftop Groundcover / Planters",
                "mature_size": "0.2–0.8 m height in shallow substrate",
                "root_considerations": "Shallow fibrous roots in lightweight engineered media (requires root barrier).",
                "water_needs": "Low–Moderate; heat-tolerant.",
                "maintenance_level": "Moderate–High (drainage & waterproofing upkeep)",
                "why_suitable": "Reduces roof surface temperature when ground tree planting is impossible.",
            },
        ]
        return {
            "planting_mode": "Building-Integrated Greenery Alternative (No Direct Ground Space)",
            "species": species,
            "alternative_note": (
                f"Direct ground tree plantation is NOT recommended (built-up footprint ~{building_footprint_pct:.1f}%). "
                f"Preliminary alternative: rooftop planters or vertical facade greenery."
            ),
            "verification_note": "Structural roof load capacity, waterproofing, access, and owner/housing society permission are NOT verified.",
        }

    return {
        "planting_mode": "No Suitable Plantation Recommended",
        "species": [],
        "alternative_note": "No suitable intervention identified from currently available data for this zone.",
        "verification_note": "Zone is occupied, water-covered, or already supports dense tree canopy.",
    }


def _row_to_zone_dict(row: tuple, surroundings_map: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    (
        zone_id, zone_label, locality_ref, is_provisional, grid_size_m, area_km2,
        centroid_lat, centroid_lon, lst_mean, lst_max, lst_min, lst_valid_pixels,
        ndvi_mean, ndvi_min, ndvi_max, ndbi_mean, ndwi_mean,
        wc_tree_pct, wc_shrub_grass_pct, wc_cropland_pct, wc_built_up_pct,
        wc_bare_pct, wc_water_pct, wc_wetland_pct, vegetation_condition,
        building_count, building_footprint_pct, road_count, road_length_m,
        road_density_km_km2, open_space_count, open_space_pct, water_feature_pct,
        primary_intervention, alternative_intervention, suitability_status,
        recommendation_summary, verification_notes, data_confidence,
        heat_priority_score, vegetation_deficit_score, human_exposure_score,
        exposure_is_proxy, exposure_proxy_note, planting_suitability_score,
        recommendation_score, eligibility_status, assumptions_json, geom_geojson,
    ) = row

    surr = (surroundings_map or {}).get(zone_id, {})
    zone_area_m2 = float(area_km2 or 0.0625) * 1_000_000.0
    planner = _derive_planner_assessment(
        zone_area_m2=zone_area_m2,
        lst_mean=lst_mean,
        ndvi_mean=ndvi_mean,
        ndbi_mean=ndbi_mean,
        wc_tree_pct=wc_tree_pct or 0.0,
        wc_shrub_grass_pct=wc_shrub_grass_pct or 0.0,
        wc_cropland_pct=wc_cropland_pct or 0.0,
        wc_bare_pct=wc_bare_pct or 0.0,
        wc_built_up_pct=wc_built_up_pct or 0.0,
        wc_water_pct=wc_water_pct or 0.0,
        wc_wetland_pct=wc_wetland_pct or 0.0,
        building_count=building_count or 0,
        building_footprint_pct=building_footprint_pct or 0.0,
        road_count=road_count or 0,
        road_length_m=road_length_m or 0.0,
        open_space_pct=open_space_pct or 0.0,
        water_feature_pct=water_feature_pct or 0.0,
        surroundings=surr,
    )

    return {
        "zone_id": zone_id,
        "zone_label": zone_label,
        "locality_ref": locality_ref,
        "is_provisional": bool(is_provisional),
        "grid_size_m": grid_size_m,
        "area_km2": area_km2,
        "centroid_lat": centroid_lat,
        "centroid_lon": centroid_lon,
        "raster_metrics": {
            "lst_mean_c": lst_mean,
            "lst_max_c": lst_max,
            "lst_min_c": lst_min,
            "lst_valid_pixels": lst_valid_pixels,
            "ndvi_mean": ndvi_mean,
            "ndvi_min": ndvi_min,
            "ndvi_max": ndvi_max,
            "ndbi_mean": ndbi_mean,
            "ndwi_mean": ndwi_mean,
            "vegetation_condition": vegetation_condition,
            "worldcover_pct": {
                "tree_cover": wc_tree_pct,
                "shrub_grassland": wc_shrub_grass_pct,
                "cropland": wc_cropland_pct,
                "built_up": wc_built_up_pct,
                "bare_sparse": wc_bare_pct,
                "water": wc_water_pct,
                "wetland": wc_wetland_pct,
            },
        },
        "osm_metrics": {
            "building_count": building_count,
            "building_footprint_pct": building_footprint_pct,
            "road_count": road_count,
            "road_length_m": road_length_m,
            "road_density_km_km2": road_density_km_km2,
            "open_space_count": open_space_count,
            "open_space_pct": open_space_pct,
            "water_feature_pct": water_feature_pct,
        },
        "surroundings": {
            "nearest_road_m": surr.get("nearest_road_m"),
            "nearest_road_label": surr.get("nearest_road_label"),
            "nearest_building_m": surr.get("nearest_building_m"),
            "nearest_water_m": surr.get("nearest_water_m"),
            "nearest_water_label": surr.get("nearest_water_label"),
            "nearby_open_spaces": surr.get("nearby_open_spaces", []),
        },
        "planner": planner,
        "recommendation": {
            "primary_intervention": primary_intervention,
            "alternative_intervention": alternative_intervention,
            "suitability_status": suitability_status,
            "recommendation_summary": recommendation_summary,
            "verification_notes": verification_notes,
            "data_confidence": data_confidence,
        },
        "scores": {
            "heat_priority_score": heat_priority_score,
            "vegetation_deficit_score": vegetation_deficit_score,
            "human_exposure_score": human_exposure_score,
            "exposure_is_proxy": bool(exposure_is_proxy),
            "exposure_proxy_note": exposure_proxy_note,
            "planting_suitability_score": planting_suitability_score,
            "recommendation_score": recommendation_score,
            "eligibility_status": eligibility_status,
            "assumptions": assumptions_json if isinstance(assumptions_json, dict) else json.loads(assumptions_json or "{}"),
        },
        "geometry": json.loads(geom_geojson) if isinstance(geom_geojson, str) else geom_geojson,
    }


_ZONE_SELECT = """
    SELECT
        z.zone_id, z.zone_label, z.locality_ref, z.is_provisional, z.grid_size_m, z.area_km2,
        z.centroid_lat, z.centroid_lon, z.lst_mean, z.lst_max, z.lst_min, z.lst_valid_pixels,
        z.ndvi_mean, z.ndvi_min, z.ndvi_max, z.ndbi_mean, z.ndwi_mean,
        z.wc_tree_pct, z.wc_shrub_grass_pct, z.wc_cropland_pct, z.wc_built_up_pct,
        z.wc_bare_pct, z.wc_water_pct, z.wc_wetland_pct, z.vegetation_condition,
        z.building_count, z.building_footprint_pct, z.road_count, z.road_length_m,
        z.road_density_km_km2, z.open_space_count, z.open_space_pct, z.water_feature_pct,
        z.primary_intervention, z.alternative_intervention, z.suitability_status,
        z.recommendation_summary, z.verification_notes, z.data_confidence,
        s.heat_priority_score, s.vegetation_deficit_score, s.human_exposure_score,
        s.exposure_is_proxy, s.exposure_proxy_note, s.planting_suitability_score,
        s.recommendation_score, s.eligibility_status, s.assumptions_json,
        ST_AsGeoJSON(z.geom) AS geom_geojson
    FROM public.mumbai_study_zones z
    JOIN public.mumbai_recommendation_scores s ON s.zone_id = z.zone_id
"""


def get_powai_overview() -> Dict[str, Any]:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    COUNT(*) AS total_zones,
                    COUNT(*) FILTER (WHERE z.lst_mean >= 40.0) AS high_heat_zones,
                    COUNT(*) FILTER (WHERE z.ndvi_mean < 0.30 AND (z.wc_water_pct + z.wc_wetland_pct) < 50) AS veg_deficit_zones,
                    COUNT(*) FILTER (WHERE s.recommendation_score >= 60.0 AND z.primary_intervention != 'No Suitable Intervention Identified') AS high_priority_zones,
                    ROUND(AVG(z.lst_mean)::numeric, 2)::float8 AS mean_lst_c,
                    ROUND(MIN(z.lst_mean)::numeric, 2)::float8 AS min_lst_c,
                    ROUND(MAX(z.lst_mean)::numeric, 2)::float8 AS max_lst_c,
                    ROUND(AVG(z.ndvi_mean)::numeric, 3)::float8 AS mean_ndvi,
                    ROUND(AVG(z.ndbi_mean)::numeric, 3)::float8 AS mean_ndbi,
                    ROUND(AVG(z.ndwi_mean)::numeric, 3)::float8 AS mean_ndwi,
                    ROUND(AVG(z.wc_tree_pct)::numeric, 1)::float8 AS avg_tree_pct,
                    ROUND(AVG(z.wc_built_up_pct)::numeric, 1)::float8 AS avg_built_pct,
                    COUNT(*) FILTER (WHERE z.primary_intervention = 'Direct Tree Plantation') AS zones_direct_tree,
                    COUNT(*) FILTER (WHERE z.primary_intervention LIKE 'Building-Integrated%%') AS zones_building_alt,
                    COUNT(*) FILTER (WHERE z.primary_intervention LIKE 'Roadside%%') AS zones_roadside_alt,
                    COUNT(*) FILTER (WHERE z.primary_intervention = 'No Suitable Intervention Identified') AS zones_no_intervention
                FROM public.mumbai_study_zones z
                JOIN public.mumbai_recommendation_scores s ON s.zone_id = z.zone_id;
            """)
            zstats = cur.fetchone()

            cur.execute("""
                SELECT
                    COUNT(*) AS total_candidates,
                    COUNT(*) FILTER (WHERE intervention_category = 'direct_tree') AS direct_tree_count,
                    COUNT(*) FILTER (WHERE intervention_category = 'rooftop_green') AS rooftop_count,
                    COUNT(*) FILTER (WHERE intervention_category = 'vertical_greenery') AS vertical_count,
                    COUNT(*) FILTER (WHERE intervention_category = 'roadside_planter') AS roadside_count
                FROM public.mumbai_plantation_candidates;
            """)
            cstats = cur.fetchone()

            cur.execute("""
                SELECT feature_category, COUNT(*)
                FROM public.mumbai_gis_features
                GROUP BY feature_category;
            """)
            osm_counts = {r[0]: int(r[1]) for r in cur.fetchall()}

    alt_count = int(cstats[2]) + int(cstats[3]) + int(cstats[4])
    return {
        "study_area": "Powai, Mumbai, Maharashtra, India",
        "bbox": {"west": 72.882, "south": 19.102, "east": 72.926, "north": 19.144},
        "center": [72.904, 19.123],
        "zone_resolution": "250 m × 250 m (Provisional Micro-Grid)",
        "total_study_zones": int(zstats[0]),
        "high_heat_zones": int(zstats[1]),
        "vegetation_deficit_zones": int(zstats[2]),
        "high_priority_zones": int(zstats[3]),
        "potential_plantation_candidates": int(cstats[1]),
        "alternative_greenery_opportunities": alt_count,
        "total_candidates": int(cstats[0]),
        "heat_statistics": {
            "mean_lst_c": zstats[4],
            "min_lst_c": zstats[5],
            "max_lst_c": zstats[6],
            "high_heat_threshold_c": 40.0,
            "source": "PostgreSQL / PostGIS public.city_rasters (Mumbai LST, ~30 m)",
            "acquisition_date": "Unavailable in database metadata",
        },
        "vegetation_statistics": {
            "mean_ndvi": zstats[7],
            "mean_ndbi": zstats[8],
            "mean_ndwi": zstats[9],
            "avg_tree_cover_pct": zstats[10],
            "avg_built_up_pct": zstats[11],
            "source": "PostgreSQL / PostGIS public.city_rasters (Sentinel-2 indices & ESA WorldCover, ~10 m)",
        },
        "osm_summary": osm_counts,
        "recommendation_summary": {
            "zones_direct_tree": int(zstats[12]),
            "zones_building_alternative": int(zstats[13]),
            "zones_roadside_alternative": int(zstats[14]),
            "zones_no_intervention": int(zstats[15]),
            "candidates_by_category": {
                "direct_tree": int(cstats[1]),
                "rooftop_green": int(cstats[2]),
                "vertical_greenery": int(cstats[3]),
                "roadside_planter": int(cstats[4]),
            },
        },
        "scoring_formula": {
            "weights": {
                "heat_priority": 0.35,
                "vegetation_deficit": 0.25,
                "human_exposure_proxy": 0.20,
                "planting_suitability": 0.20,
            },
            "exposure_proxy_note": "OSM building footprint + road density proxy (verified population grid unavailable).",
        },
        "disclaimer": DATA_DISCLAIMER,
    }


def get_all_zones() -> Dict[str, Any]:
    surroundings_map = _load_surroundings_cache()
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_ZONE_SELECT + " ORDER BY s.recommendation_score DESC, z.zone_id;")
            rows = cur.fetchall()

    zones = [_row_to_zone_dict(r, surroundings_map) for r in rows]
    features = [
        {
            "type": "Feature",
            "geometry": z["geometry"],
            "properties": {
                "zone_id": z["zone_id"],
                "zone_label": z["zone_label"],
                "locality_ref": z["locality_ref"],
                "is_provisional": z["is_provisional"],
                "centroid_lat": z["centroid_lat"],
                "centroid_lon": z["centroid_lon"],
                "lst_mean_c": z["raster_metrics"]["lst_mean_c"],
                "lst_max_c": z["raster_metrics"]["lst_max_c"],
                "ndvi_mean": z["raster_metrics"]["ndvi_mean"],
                "ndbi_mean": z["raster_metrics"]["ndbi_mean"],
                "ndwi_mean": z["raster_metrics"]["ndwi_mean"],
                "vegetation_condition": z["raster_metrics"]["vegetation_condition"],
                "wc_tree_pct": z["raster_metrics"]["worldcover_pct"]["tree_cover"],
                "wc_built_up_pct": z["raster_metrics"]["worldcover_pct"]["built_up"],
                "open_space_pct": z["osm_metrics"]["open_space_pct"],
                "building_count": z["osm_metrics"]["building_count"],
                "road_count": z["osm_metrics"]["road_count"],
                "road_length_m": z["osm_metrics"]["road_length_m"],
                "water_feature_pct": z["osm_metrics"]["water_feature_pct"],
                "suitability_level": z["planner"]["suitability_level"],
                "estimated_available_area_m2": z["planner"]["estimated_available_area_m2"],
                "max_tree_capacity": z["planner"]["max_tree_capacity"],
                "direct_plantation_feasible": z["planner"]["direct_plantation_feasible"],
                "nearest_road_m": z["surroundings"]["nearest_road_m"],
                "nearest_road_label": z["surroundings"]["nearest_road_label"],
                "nearest_building_m": z["surroundings"]["nearest_building_m"],
                "nearest_water_m": z["surroundings"]["nearest_water_m"],
                "nearby_open_spaces": z["surroundings"]["nearby_open_spaces"],
                "primary_intervention": z["recommendation"]["primary_intervention"],
                "alternative_intervention": z["recommendation"]["alternative_intervention"],
                "suitability_status": z["recommendation"]["suitability_status"],
                "recommendation_score": z["scores"]["recommendation_score"],
                "heat_priority_score": z["scores"]["heat_priority_score"],
                "vegetation_deficit_score": z["scores"]["vegetation_deficit_score"],
                "human_exposure_score": z["scores"]["human_exposure_score"],
                "planting_suitability_score": z["scores"]["planting_suitability_score"],
                "eligibility_status": z["scores"]["eligibility_status"],
            },
        }
        for z in zones
    ]
    return {
        "count": len(zones),
        "zones": [{k: v for k, v in z.items() if k != "geometry"} for z in zones],
        "geojson": {"type": "FeatureCollection", "features": features},
        "disclaimer": DATA_DISCLAIMER,
    }


def get_zone_detail(zone_id: str) -> Optional[Dict[str, Any]]:
    surroundings_map = _load_surroundings_cache()
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_ZONE_SELECT + " WHERE z.zone_id = %s;", (zone_id,))
            row = cur.fetchone()
            if not row:
                return None
            zone = _row_to_zone_dict(row, surroundings_map)

            cur.execute("""
                SELECT candidate_id, candidate_name, intervention_category, intervention_label,
                       alternative_intervention, evidence_source, suitability_status,
                       lst_c, ndvi, recommendation_score, reason, verification_required, lat, lon
                FROM public.mumbai_plantation_candidates
                WHERE zone_id = %s
                ORDER BY recommendation_score DESC, candidate_id;
            """, (zone_id,))
            cands = [
                {
                    "candidate_id": r[0],
                    "candidate_name": r[1],
                    "intervention_category": r[2],
                    "intervention_label": r[3],
                    "alternative_intervention": r[4],
                    "evidence_source": r[5],
                    "suitability_status": r[6],
                    "lst_c": r[7],
                    "ndvi": r[8],
                    "recommendation_score": r[9],
                    "reason": r[10],
                    "verification_required": r[11],
                    "lat": r[12],
                    "lon": r[13],
                }
                for r in cur.fetchall()
            ]
    zone["candidates"] = cands
    zone["disclaimer"] = DATA_DISCLAIMER
    return zone


def find_best_plantation_spot(trees_requested: int) -> Dict[str, Any]:
    """
    Analyse all Powai zones to find the best matching location (or combined nearby
    locations) for the user's requested number of trees.
    """
    if trees_requested < 1:
        raise ValueError("Number of trees must be a positive whole number.")

    all_data = get_all_zones()
    zones = all_data["zones"]

    # Eligible direct-ground plantation zones sorted by multi-factor suitability
    eligible = [
        z for z in zones
        if z["planner"]["direct_plantation_feasible"] and z["planner"]["max_tree_capacity"] > 0
    ]

    total_powai_capacity = sum(z["planner"]["max_tree_capacity"] for z in eligible)

    if not eligible:
        return {
            "status": "no_suitable_location",
            "trees_requested": trees_requested,
            "total_allocated_trees": 0,
            "total_estimated_powai_capacity": 0,
            "message": "No suitable ground plantation location was identified from currently available Powai spatial data.",
            "selected_zones": [],
            "alternative_zones": [],
            "disclaimer": DATA_DISCLAIMER,
        }

    def planner_rank_key(z: Dict[str, Any]):
        p = z["planner"]
        r = z["raster_metrics"]
        o = z["osm_metrics"]
        # Balance: suitability tier (High > Moderate), thermal need, veg deficit, low building crowding, usable area
        tier_bonus = 20.0 if p["suitability_level"] == "High" else 0.0
        heat_factor = _clamp(((r["lst_mean_c"] or 39.0) - 32.0) / 16.0 * 100.0)
        veg_def = _clamp(((0.55 - (r["ndvi_mean"] or 0.30)) / 0.65) * 100.0)
        space_factor = _clamp(p["estimated_available_area_m2"] / 15000.0 * 100.0)
        setback_factor = _clamp(100.0 - (o["building_footprint_pct"] or 0.0) * 3.0)
        composite = (
            tier_bonus
            + 0.30 * heat_factor
            + 0.25 * veg_def
            + 0.25 * space_factor
            + 0.20 * setback_factor
        )
        return round(composite, 2)

    for z in eligible:
        z["_planner_rank_score"] = planner_rank_key(z)

    eligible.sort(key=lambda z: z["_planner_rank_score"], reverse=True)

    # 1. Check if any single zone can comfortably accommodate all requested trees
    single_fits = [z for z in eligible if z["planner"]["max_tree_capacity"] >= trees_requested]

    if single_fits:
        best = single_fits[0]
        alternatives = [z for z in single_fits[1:5]]
        if len(alternatives) < 4:
            seen = {best["zone_id"], *[a["zone_id"] for a in alternatives]}
            for z in eligible:
                if z["zone_id"] not in seen:
                    alternatives.append(z)
                    seen.add(z["zone_id"])
                if len(alternatives) >= 4:
                    break

        usable = best["planner"]["estimated_available_area_m2"]
        cap = best["planner"]["max_tree_capacity"]
        return {
            "status": "single_zone_match",
            "trees_requested": trees_requested,
            "total_allocated_trees": trees_requested,
            "total_estimated_powai_capacity": total_powai_capacity,
            "primary_zone_id": best["zone_id"],
            "zoom_target": {
                "longitude": best["centroid_lon"],
                "latitude": best["centroid_lat"],
                "zoom": 15.6,
            },
            "summary_explanation": (
                f"{best['zone_id']} ({best['locality_ref']}) was selected as the top-ranked site for {trees_requested} trees. "
                f"It provides an estimated ~{usable:,} m² of open/grass/bare ground (capacity up to ~{cap:,} trees at 25 m²/tree spacing), "
                f"high thermal need ({best['raster_metrics']['lst_mean_c']}°C mean LST), and low building footprint encroachment "
                f"({best['osm_metrics']['building_footprint_pct']}%)."
            ),
            "selected_zones": [
                {
                    **best,
                    "allocated_trees": trees_requested,
                }
            ],
            "alternative_zones": alternatives,
            "limitations": (
                "Available area and tree capacity are preliminary estimates from 10 m ESA WorldCover open land (×70% layout factor). "
                "Confirm land ownership, soil depth, underground utilities, and municipal/institutional permission before planting."
            ),
            "disclaimer": DATA_DISCLAIMER,
        }

    # 2. No single zone fits -> combine suitable nearby zones starting from highest-ranked anchor
    anchor = eligible[0]
    anchor_lat, anchor_lon = anchor["centroid_lat"], anchor["centroid_lon"]

    # Sort remaining zones balancing quality and proximity to anchor so combined sites stay clustered
    def cluster_key(z: Dict[str, Any]):
        if z["zone_id"] == anchor["zone_id"]:
            return 1e9
        dist_m = _haversine_m(anchor_lat, anchor_lon, z["centroid_lat"], z["centroid_lon"])
        proximity_bonus = max(0.0, 40.0 - dist_m / 60.0)
        return z["_planner_rank_score"] + proximity_bonus

    clustered = sorted(eligible, key=cluster_key, reverse=True)
    selected_zones = []
    remaining = trees_requested
    for z in clustered:
        if remaining <= 0:
            break
        cap = z["planner"]["max_tree_capacity"]
        alloc = min(cap, remaining)
        selected_zones.append({**z, "allocated_trees": alloc})
        remaining -= alloc

    total_allocated = sum(z["allocated_trees"] for z in selected_zones)
    selected_ids = {z["zone_id"] for z in selected_zones}
    alternatives = [z for z in eligible if z["zone_id"] not in selected_ids][:4]

    if remaining > 0:
        status = "partial_capacity"
        explanation = (
            f"Requested {trees_requested:,} trees exceeds Powai's total estimated open-ground planting capacity "
            f"(~{total_powai_capacity:,} trees across {len(eligible)} suitable provisional zones at 25 m²/tree). "
            f"Allocated {total_allocated:,} trees across all {len(selected_zones)} suitable zones; the remaining "
            f"{remaining:,} trees would require verified rooftop/roadside alternatives or areas outside this study boundary."
        )
    else:
        status = "multi_zone_match"
        explanation = (
            f"No single 250 m provisional zone has sufficient estimated open space for {trees_requested:,} trees. "
            f"Combined {len(selected_zones)} nearby suitable zones anchored around {anchor['zone_id']} ({anchor['locality_ref']}) "
            f"with total estimated capacity matching {total_allocated:,} trees."
        )

    return {
        "status": status,
        "trees_requested": trees_requested,
        "total_allocated_trees": total_allocated,
        "total_estimated_powai_capacity": total_powai_capacity,
        "primary_zone_id": selected_zones[0]["zone_id"],
        "zoom_target": {
            "longitude": selected_zones[0]["centroid_lon"],
            "latitude": selected_zones[0]["centroid_lat"],
            "zoom": 14.5,
        },
        "summary_explanation": explanation,
        "selected_zones": selected_zones,
        "alternative_zones": alternatives,
        "limitations": (
            "Multi-zone allocation combines preliminary 10 m satellite open-ground estimates across provisional 250 m cells. "
            "On-site survey is required to verify parcel access, ownership, utilities, and soil depth."
        ),
        "disclaimer": DATA_DISCLAIMER,
    }


def _candidate_select_sql() -> str:
    return """
        SELECT c.candidate_id, c.zone_id, z.zone_label, z.locality_ref,
               c.osm_id, c.candidate_name, c.intervention_category, c.intervention_label,
               c.alternative_intervention, c.evidence_source, c.suitability_status,
               c.lst_c, c.ndvi, c.ndbi, c.ndwi, c.landcover_class,
               c.heat_priority_score, c.vegetation_deficit_score, c.human_exposure_score,
               c.planting_suitability_score, c.recommendation_score,
               c.reason, c.verification_required, c.lat, c.lon,
               ST_AsGeoJSON(c.geom) AS geom_geojson
        FROM public.mumbai_plantation_candidates c
        JOIN public.mumbai_study_zones z ON z.zone_id = c.zone_id
    """


def _row_to_candidate(r: tuple) -> Dict[str, Any]:
    return {
        "candidate_id": r[0],
        "zone_id": r[1],
        "zone_label": r[2],
        "locality_ref": r[3],
        "osm_id": r[4],
        "candidate_name": r[5],
        "intervention_category": r[6],
        "intervention_label": r[7],
        "alternative_intervention": r[8],
        "evidence_source": r[9],
        "suitability_status": r[10],
        "lst_c": r[11],
        "ndvi": r[12],
        "ndbi": r[13],
        "ndwi": r[14],
        "landcover_class": r[15],
        "scores": {
            "heat_priority_score": r[16],
            "vegetation_deficit_score": r[17],
            "human_exposure_score": r[18],
            "planting_suitability_score": r[19],
            "recommendation_score": r[20],
        },
        "reason": r[21],
        "verification_required": r[22],
        "lat": r[23],
        "lon": r[24],
        "geometry": json.loads(r[25]) if isinstance(r[25], str) else r[25],
    }


def get_candidates(
    category: Optional[str] = None,
    zone_id: Optional[str] = None,
    min_score: Optional[float] = None,
) -> Dict[str, Any]:
    clauses: List[str] = []
    params: List[Any] = []
    if category and category not in ("all", "high_priority"):
        clauses.append("c.intervention_category = %s")
        params.append(category)
    if category == "high_priority":
        clauses.append("c.recommendation_score >= 60.0")
    if zone_id:
        clauses.append("c.zone_id = %s")
        params.append(zone_id)
    if min_score is not None:
        clauses.append("c.recommendation_score >= %s")
        params.append(min_score)

    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_candidate_select_sql() + where_sql + " ORDER BY c.recommendation_score DESC, c.candidate_id;", params)
            rows = cur.fetchall()

    items = [_row_to_candidate(r) for r in rows]
    features = [
        {
            "type": "Feature",
            "geometry": item["geometry"],
            "properties": {k: v for k, v in item.items() if k != "geometry"},
        }
        for item in items
    ]
    return {
        "count": len(items),
        "candidates": [{k: v for k, v in item.items() if k != "geometry"} for item in items],
        "geojson": {"type": "FeatureCollection", "features": features},
    }


def get_candidate_detail(candidate_id: str) -> Optional[Dict[str, Any]]:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_candidate_select_sql() + " WHERE c.candidate_id = %s;", (candidate_id,))
            row = cur.fetchone()
    if not row:
        return None
    item = _row_to_candidate(row)
    item["disclaimer"] = DATA_DISCLAIMER
    return item


def get_recommendations(filter_type: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
    surroundings_map = _load_surroundings_cache()
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            clauses = []
            params: List[Any] = []
            if filter_type == "direct_tree":
                clauses.append("z.primary_intervention = 'Direct Tree Plantation'")
            elif filter_type == "rooftop_green":
                clauses.append("EXISTS (SELECT 1 FROM public.mumbai_plantation_candidates c WHERE c.zone_id = z.zone_id AND c.intervention_category = 'rooftop_green')")
            elif filter_type == "vertical_greenery":
                clauses.append("EXISTS (SELECT 1 FROM public.mumbai_plantation_candidates c WHERE c.zone_id = z.zone_id AND c.intervention_category = 'vertical_greenery')")
            elif filter_type == "roadside_planter":
                clauses.append("(z.primary_intervention LIKE 'Roadside%%' OR EXISTS (SELECT 1 FROM public.mumbai_plantation_candidates c WHERE c.zone_id = z.zone_id AND c.intervention_category = 'roadside_planter'))")
            elif filter_type == "high_priority":
                clauses.append("s.recommendation_score >= 60.0 AND z.primary_intervention != 'No Suitable Intervention Identified'")

            where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(limit)
            cur.execute(
                _ZONE_SELECT + where_sql + " ORDER BY s.recommendation_score DESC, z.zone_id LIMIT %s;",
                params,
            )
            zones = [_row_to_zone_dict(r, surroundings_map) for r in cur.fetchall()]

    return {
        "filter": filter_type or "all",
        "count": len(zones),
        "recommendations": [
            {
                "zone_id": z["zone_id"],
                "zone_label": z["zone_label"],
                "locality_ref": z["locality_ref"],
                "lst_mean_c": z["raster_metrics"]["lst_mean_c"],
                "ndvi_mean": z["raster_metrics"]["ndvi_mean"],
                "vegetation_condition": z["raster_metrics"]["vegetation_condition"],
                "suitability_level": z["planner"]["suitability_level"],
                "estimated_available_area_m2": z["planner"]["estimated_available_area_m2"],
                "max_tree_capacity": z["planner"]["max_tree_capacity"],
                "primary_intervention": z["recommendation"]["primary_intervention"],
                "alternative_intervention": z["recommendation"]["alternative_intervention"],
                "suitability_status": z["recommendation"]["suitability_status"],
                "recommendation_summary": z["recommendation"]["recommendation_summary"],
                "verification_notes": z["recommendation"]["verification_notes"],
                "recommendation_score": z["scores"]["recommendation_score"],
                "eligibility_status": z["scores"]["eligibility_status"],
                "scores": z["scores"],
            }
            for z in zones
        ],
        "disclaimer": DATA_DISCLAIMER,
    }


def get_layer_geojson(layer: str) -> Dict[str, Any]:
    layer_key = (layer or "heat").strip().lower()
    if layer_key in ("heat", "vegetation", "recommendation", "suitability"):
        zones_res = get_all_zones()
        fc = zones_res["geojson"]
        fc["metadata"] = {"layer": layer_key, "disclaimer": DATA_DISCLAIMER}
        return fc

    if layer_key in ("buildings", "roads", "open_spaces", "water"):
        cat_map = {
            "buildings": "building",
            "roads": "road",
            "open_spaces": "open_space",
            "water": "water",
        }
        cat = cat_map[layer_key]
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT feature_id, osm_id, feature_subtype, name, area_m2, length_m,
                           ST_AsGeoJSON(geom)
                    FROM public.mumbai_gis_features
                    WHERE feature_category = %s
                    ORDER BY area_m2 DESC, length_m DESC
                    LIMIT 3000;
                """, (cat,))
                features = [
                    {
                        "type": "Feature",
                        "geometry": json.loads(r[6]),
                        "properties": {
                            "feature_id": r[0],
                            "osm_id": r[1],
                            "subtype": r[2],
                            "name": r[3],
                            "area_m2": r[4],
                            "length_m": r[5],
                            "category": cat,
                        },
                    }
                    for r in cur.fetchall()
                ]
        return {
            "type": "FeatureCollection",
            "features": features,
            "metadata": {"layer": layer_key, "count": len(features), "source": "OpenStreetMap"},
        }

    raise ValueError(
        f"Unknown layer '{layer}'. Supported: suitability, heat, vegetation, recommendation, buildings, roads, open_spaces, water."
    )
