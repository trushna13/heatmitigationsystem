"""
Mumbai Scenarios Router — Powai Tree Plantation & Alternative Greenery API.

All endpoints are scoped under `/api/v1/mumbai-scenarios` and operate
independently of the existing 20-city routes.
"""

from typing import Optional
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from api.services.mumbai_scenarios_service import (
    find_best_plantation_spot,
    get_all_zones,
    get_candidate_detail,
    get_candidates,
    get_layer_geojson,
    get_powai_overview,
    get_recommendations,
    get_zone_detail,
)
from api.services.mumbai_zone_workspace_service import (
    get_zone_workspace,
    simulate_zone_plantation,
)

router = APIRouter(prefix="/api/v1/mumbai-scenarios", tags=["mumbai-scenarios"])


class ZoneSimulateRequest(BaseModel):
    opportunity_id: str = Field(..., description="Selected opportunity ID within the zone")
    species_id: str = Field(..., description="Selected species ID from the opportunity's recommended list")
    tree_count: int = Field(..., ge=1, description="Number of trees/units to place")


@router.get("/overview")
async def mumbai_scenarios_overview():
    """Study-area summary, zone/heat/vegetation stats, and recommendation overview for Powai."""
    try:
        return get_powai_overview()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load Powai overview: {exc}")


@router.get("/zones")
async def mumbai_scenarios_zones():
    """Return all provisional 250 m Powai micro-grid zones with raster, OSM, and score metrics."""
    try:
        return get_all_zones()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load Powai zones: {exc}")


@router.get("/zones/{zone_id}")
async def mumbai_scenarios_zone_detail(zone_id: str):
    """Return full raster, OSM, score breakdown, and candidate details for one Powai zone."""
    zone = get_zone_detail(zone_id)
    if not zone:
        raise HTTPException(status_code=404, detail=f"Powai zone '{zone_id}' not found.")
    return zone


@router.get("/zones/{zone_id}/workspace")
async def mumbai_scenarios_zone_workspace(zone_id: str):
    """Return strictly zone-scoped GIS layers, WorldCover vegetation, and plantation opportunities."""
    ws = get_zone_workspace(zone_id)
    if not ws:
        raise HTTPException(status_code=404, detail=f"Powai zone '{zone_id}' not found.")
    return ws


@router.post("/zones/{zone_id}/simulate")
async def mumbai_scenarios_zone_simulate(zone_id: str, request: ZoneSimulateRequest):
    """Simulate placing proposed trees/plants inside an opportunity in the selected grid square."""
    try:
        return simulate_zone_plantation(
            zone_id=zone_id,
            opportunity_id=request.opportunity_id,
            species_id=request.species_id,
            tree_count=request.tree_count,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Simulation failed: {exc}")


@router.get("/candidates")
async def mumbai_scenarios_candidates(
    category: Optional[str] = Query(
        None,
        description="Filter by category: all, direct_tree, rooftop_green, vertical_greenery, roadside_planter, high_priority",
    ),
    zone_id: Optional[str] = Query(None, description="Filter candidates within a specific Powai zone"),
    min_score: Optional[float] = Query(None, ge=0, le=100, description="Minimum recommendation score (0-100)"),
):
    """Return potential ground plantation and alternative building/roadside greenery candidates."""
    try:
        return get_candidates(category=category, zone_id=zone_id, min_score=min_score)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load candidates: {exc}")


@router.get("/candidates/{candidate_id}")
async def mumbai_scenarios_candidate_detail(candidate_id: str):
    """Return complete candidate details, evidence source, and verification requirements."""
    cand = get_candidate_detail(candidate_id)
    if not cand:
        raise HTTPException(status_code=404, detail=f"Candidate '{candidate_id}' not found.")
    return cand


@router.get("/recommendations")
async def mumbai_scenarios_recommendations(
    filter: Optional[str] = Query(
        None,
        description="Filter: all, direct_tree, rooftop_green, vertical_greenery, roadside_planter, high_priority",
    ),
    limit: int = Query(150, ge=1, le=500),
):
    """Return ranked Powai intervention recommendations with transparent scoring & alternatives."""
    try:
        return get_recommendations(filter_type=filter, limit=limit)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load recommendations: {exc}")


@router.get("/find-best-spot")
async def mumbai_scenarios_find_best_spot(
    trees: int = Query(..., ge=1, description="Positive whole number of trees to plant"),
):
    """Find the most suitable Powai location(s) for the requested number of trees."""
    try:
        return find_best_plantation_spot(trees)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to compute best spot: {exc}")


@router.get("/layers")
async def mumbai_scenarios_layers(
    layer: str = Query(
        "heat",
        description="Map layer: heat, vegetation, recommendation, buildings, roads, open_spaces, water",
    ),
):
    """Return GeoJSON FeatureCollection for the requested Powai map layer."""
    try:
        return get_layer_geojson(layer)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load layer '{layer}': {exc}")
