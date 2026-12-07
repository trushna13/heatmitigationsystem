import { useState, useEffect, useMemo, useCallback } from 'react';
import { useParams, useNavigate, useLocation } from 'react-router-dom';
import DeckGL from '@deck.gl/react';
import { GeoJsonLayer, ScatterplotLayer } from '@deck.gl/layers';
import { FlyToInterpolator } from '@deck.gl/core';
import Map from 'react-map-gl/maplibre';
import {
  ArrowLeft,
  Plus,
  Minus,
  Crosshair,
  ChevronDown,
  ChevronUp,
  Layers,
  X,
  RotateCcw,
  SlidersHorizontal,
} from 'lucide-react';
import 'maplibre-gl/dist/maplibre-gl.css';
import { API_BASE } from '../api';
import './MumbaiZoneDashboard.css';

const SATELLITE_STYLE = {
  version: 8,
  sources: {
    'esri-world-imagery': {
      type: 'raster',
      tiles: [
        'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
      ],
      tileSize: 256,
      attribution: 'Tiles &copy; Esri',
      maxzoom: 19,
    },
  },
  layers: [{ id: 'esri-satellite-layer', type: 'raster', source: 'esri-world-imagery' }],
};

// Clean, light-toned 2D urban planning basemap style (CartoDB Positron)
const STREET_STYLE = 'https://basemaps.cartocdn.com/gl/positron-gl-style/style.json';

const formatINR = (val) =>
  new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 0 }).format(
    Number(val) || 0
  );

function AccordionSection({ title, defaultOpen = false, children }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className="mzd-accordion">
      <button type="button" className="mzd-accordion-btn" onClick={() => setOpen((o) => !o)}>
        <span>{title}</span>
        {open ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
      </button>
      {open && <div className="mzd-accordion-body">{children}</div>}
    </div>
  );
}

function getRoadWidthMeters(subtype) {
  if (subtype === 'primary' || subtype === 'primary_link') return 8.5;
  if (subtype === 'secondary' || subtype === 'secondary_link') return 7.0;
  if (subtype === 'tertiary' || subtype === 'tertiary_link') return 5.5;
  if (subtype === 'residential' || subtype === 'unclassified' || subtype === 'living_street') return 4.2;
  return 2.6;
}

export default function MumbaiZoneDashboard() {
  const { zoneId } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const passedSummary = location.state?.zoneSummary || null;

  const [workspace, setWorkspace] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  // Basemap & Before/After mode
  const [basemap, setBasemap] = useState('satellite'); // 'satellite' | 'street'
  const [viewMode, setViewMode] = useState('before'); // 'before' | 'after'
  const [legendExpanded, setLegendExpanded] = useState(true);

  // Color-coded individual layer toggles
  const [visibleLayers, setVisibleLayers] = useState({
    existing_vegetation: true,
    proposed_plantation: true,
    water: true,
    buildings: true,
    roads: true,
    roadside_ops: true,
    vertical_ops: true,
    restricted: true,
  });

  const [viewState, setViewState] = useState({
    longitude: passedSummary?.centroid_lon || 72.904,
    latitude: passedSummary?.centroid_lat || 19.123,
    zoom: 17.0,
    pitch: 0,
    bearing: 0,
  });

  const [hoverInfo, setHoverInfo] = useState(null);
  const [selectedOppId, setSelectedOppId] = useState(null);
  const [selectedTreeMarker, setSelectedTreeMarker] = useState(null);

  // Simulator popup & state
  const [isSimModalOpen, setIsSimModalOpen] = useState(false);
  const [selectedSpeciesId, setSelectedSpeciesId] = useState('');
  const [treeQtyInput, setTreeQtyInput] = useState('10');
  const [previewSim, setPreviewSim] = useState(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [simResult, setSimResult] = useState(null);
  const [simError, setSimError] = useState(null);

  // Fetch strictly zone-scoped workspace on load or refresh
  useEffect(() => {
    let cancelled = false;
    fetch(`${API_BASE}/api/v1/mumbai-scenarios/zones/${encodeURIComponent(zoneId)}/workspace`)
      .then((res) => {
        if (!res.ok) throw new Error(`Zone '${zoneId}' not found (HTTP ${res.status})`);
        return res.json();
      })
      .then((data) => {
        if (cancelled) return;
        setWorkspace(data);
        setViewState({
          longitude: data.zone.centroid_lon,
          latitude: data.zone.centroid_lat,
          zoom: 17.0,
          pitch: 0,
          bearing: 0,
        });
        if (data.opportunities && data.opportunities.length > 0) {
          const first = data.opportunities[0];
          setSelectedOppId(first.opportunity_id);
          if (first.recommended_species?.length > 0) {
            const firstSp = first.recommended_species[0];
            setSelectedSpeciesId(firstSp.species_id);
            const cap =
              first.opportunity_type === 'open_ground'
                ? Math.floor(first.available_area_m2 / firstSp.spacing_m2)
                : first.max_tree_capacity;
            setTreeQtyInput(String(Math.max(1, Math.min(20, cap))));
          }
        }
      })
      .catch((err) => {
        if (!cancelled) {
          console.error('Failed to load zone workspace:', err);
          setError(err.message || 'Could not load grid square data.');
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [zoneId]);

  const selectedOpportunity = useMemo(() => {
    if (!workspace?.opportunities) return null;
    return workspace.opportunities.find((o) => o.opportunity_id === selectedOppId) || null;
  }, [workspace, selectedOppId]);

  const selectedSpecies = useMemo(() => {
    if (!selectedOpportunity?.recommended_species) return null;
    return (
      selectedOpportunity.recommended_species.find((s) => s.species_id === selectedSpeciesId) ||
      selectedOpportunity.recommended_species[0] ||
      null
    );
  }, [selectedOpportunity, selectedSpeciesId]);

  const maxSpeciesCapacity = useMemo(() => {
    if (!selectedOpportunity || !selectedSpecies) return 0;
    if (selectedOpportunity.opportunity_type === 'open_ground') {
      return Math.floor(selectedOpportunity.available_area_m2 / selectedSpecies.spacing_m2);
    }
    return selectedOpportunity.max_tree_capacity;
  }, [selectedOpportunity, selectedSpecies]);

  const validationError = useMemo(() => {
    if (!isSimModalOpen || !selectedOpportunity || !selectedSpecies) return null;
    const trimmed = treeQtyInput.trim();
    if (!/^\d+$/.test(trimmed)) return 'Enter a positive whole number of trees.';
    const qty = parseInt(trimmed, 10);
    if (qty < 1) return 'Tree quantity must be at least 1.';
    if (qty > maxSpeciesCapacity) {
      return `Maximum capacity for ${selectedSpecies.common_name} here is ${maxSpeciesCapacity} units.`;
    }
    return null;
  }, [isSimModalOpen, selectedOpportunity, selectedSpecies, treeQtyInput, maxSpeciesCapacity]);

  // Live preview calculation via backend simulate endpoint whenever modal is open & inputs are valid
  useEffect(() => {
    if (!isSimModalOpen || !selectedOpportunity || !selectedSpecies || validationError) {
      return;
    }
    const qty = parseInt(treeQtyInput.trim(), 10);
    let cancelled = false;
    const timer = setTimeout(() => {
      setSimError(null);
      setPreviewLoading(true);
      fetch(`${API_BASE}/api/v1/mumbai-scenarios/zones/${encodeURIComponent(zoneId)}/simulate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          opportunity_id: selectedOpportunity.opportunity_id,
          species_id: selectedSpecies.species_id,
          tree_count: qty,
        }),
      })
        .then(async (res) => {
          const body = await res.json();
          if (!res.ok) throw new Error(body.detail || `Simulation HTTP ${res.status}`);
          return body;
        })
        .then((data) => {
          if (!cancelled) setPreviewSim(data);
        })
        .catch((err) => {
          if (!cancelled) {
            setPreviewSim(null);
            setSimError(err.message || 'Unable to calculate simulation.');
          }
        })
        .finally(() => {
          if (!cancelled) setPreviewLoading(false);
        });
    }, 180);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [isSimModalOpen, zoneId, selectedOpportunity, selectedSpecies, treeQtyInput, validationError]);

  const activeSimError = validationError || simError;
  const activePreviewSim = validationError ? null : previewSim;

  const handleSelectOpportunity = useCallback((opp) => {
    setSelectedOppId(opp.opportunity_id);
    setSelectedTreeMarker(null);
    setSimError(null);
    if (opp.recommended_species?.length > 0) {
      const sp = opp.recommended_species[0];
      setSelectedSpeciesId(sp.species_id);
      const cap =
        opp.opportunity_type === 'open_ground'
          ? Math.floor(opp.available_area_m2 / sp.spacing_m2)
          : opp.max_tree_capacity;
      setTreeQtyInput(String(Math.max(1, Math.min(20, cap))));
    }
  }, []);

  const handleApplySimulation = useCallback(() => {
    if (!activePreviewSim || activeSimError) return;
    setSimResult(activePreviewSim);
    setSelectedTreeMarker(null);
    setViewMode('after');
    setVisibleLayers((prev) => ({ ...prev, proposed_plantation: true }));
    setIsSimModalOpen(false);
  }, [activePreviewSim, activeSimError]);

  const handleResetSimulation = useCallback(() => {
    setSimResult(null);
    setSelectedTreeMarker(null);
    setViewMode('before');
    setSimError(null);
  }, []);

  const toggleLayer = (key) => {
    setVisibleLayers((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const handleZoomIn = () =>
    setViewState((v) => ({
      ...v,
      zoom: Math.min(20, v.zoom + 0.7),
      transitionDuration: 220,
      transitionInterpolator: new FlyToInterpolator(),
    }));

  const handleZoomOut = () =>
    setViewState((v) => ({
      ...v,
      zoom: Math.max(14, v.zoom - 0.7),
      transitionDuration: 220,
      transitionInterpolator: new FlyToInterpolator(),
    }));

  const handleResetView = () => {
    if (!workspace?.zone) return;
    setViewState({
      longitude: workspace.zone.centroid_lon,
      latitude: workspace.zone.centroid_lat,
      zoom: 17.0,
      pitch: 0,
      bearing: 0,
      transitionDuration: 450,
      transitionInterpolator: new FlyToInterpolator(),
    });
  };

  // Separate restricted open spaces (sports pitches, dense woods/forests) & restricted water/occupied cues
  const derivedGeoLayers = useMemo(() => {
    if (!workspace) return null;
    const { layers: lyr, opportunities, zone } = workspace;

    const restrictedFeatures = [];
    const parkGreenFeatures = [];

    (lyr.open_spaces?.features || []).forEach((f) => {
      const sub = f.properties?.subtype;
      if (sub === 'pitch' || sub === 'wood' || sub === 'forest') {
        restrictedFeatures.push({
          ...f,
          properties: {
            ...f.properties,
            restricted_reason:
              sub === 'pitch'
                ? 'Restricted: Active sports pitch / playground'
                : 'Restricted: Existing forest / dense woodland canopy',
          },
        });
      } else {
        parkGreenFeatures.push(f);
      }
    });

    // If entire square is marked Low suitability (water/occupied/closed canopy) and no open patches exist,
    // represent the restricted boundary area cleanly when Restricted layer is toggled on.
    const wc = zone?.raster_metrics?.worldcover_pct || {};
    const isRestrictedSquare =
      zone?.planner?.suitability_level === 'Low' &&
      (lyr.potential_areas?.features?.length || 0) === 0;
    if (isRestrictedSquare && lyr.boundary?.features?.[0]) {
      restrictedFeatures.push({
        ...lyr.boundary.features[0],
        properties: {
          restricted_reason:
            (wc.water || 0) >= 40
              ? 'Restricted: Surface water / wetland'
              : (wc.tree_cover || 0) >= 75
              ? 'Restricted: Dense existing canopy'
              : 'Restricted / Unsuitable: Occupied built-up land',
        },
      });
    }

    const filteredOpportunities = (opportunities || []).filter((opp) => {
      if (opp.opportunity_type === 'open_ground') return visibleLayers.proposed_plantation;
      if (opp.opportunity_type === 'roadside') return visibleLayers.roadside_ops;
      if (opp.opportunity_type === 'building_alternative') return visibleLayers.vertical_ops;
      return true;
    });

    return {
      restrictedFc: { type: 'FeatureCollection', features: restrictedFeatures },
      parksFc: { type: 'FeatureCollection', features: parkGreenFeatures },
      filteredOpportunities,
    };
  }, [workspace, visibleLayers]);

  const layers = useMemo(() => {
    if (!workspace || !derivedGeoLayers) return [];
    const { layers: lyr } = workspace;
    const { restrictedFc, parksFc, filteredOpportunities } = derivedGeoLayers;
    const isStreet = basemap === 'street';
    const out = [];

    // Soft architectural ground fill inside selected square in 2D Street Map mode
    if (isStreet && lyr.boundary) {
      out.push(
        new GeoJsonLayer({
          id: 'zone-2d-canvas',
          data: lyr.boundary,
          pickable: false,
          stroked: false,
          filled: true,
          getFillColor: [248, 250, 252, 210],
        })
      );
    }

    // 1. Green: Existing Trees, Parks, Gardens & Vegetation (10 m ESA WorldCover + OSM Parks)
    if (visibleLayers.existing_vegetation && lyr.existing_vegetation) {
      out.push(
        new GeoJsonLayer({
          id: `zone-existing-veg-${basemap}`,
          data: lyr.existing_vegetation,
          pickable: true,
          stroked: isStreet,
          filled: true,
          lineWidthMinPixels: 0.5,
          getLineColor: [22, 163, 74, 140],
          getFillColor: (d) =>
            d.properties.veg_type === 'tree_canopy'
              ? isStreet
                ? [34, 197, 94, 155]
                : [34, 197, 94, 110]
              : isStreet
              ? [134, 239, 172, 140]
              : [134, 239, 172, 85],
        })
      );
    }

    if (visibleLayers.existing_vegetation && parksFc.features.length > 0) {
      out.push(
        new GeoJsonLayer({
          id: `zone-parks-gardens-${basemap}`,
          data: parksFc,
          pickable: true,
          stroked: true,
          filled: true,
          lineWidthMinPixels: 1.5,
          getLineColor: [21, 128, 61, 220],
          getFillColor: isStreet ? [187, 247, 208, 170] : [74, 222, 128, 70],
        })
      );
    }

    // 2. Blue: Water Bodies
    if (visibleLayers.water && lyr.water && lyr.water.features.length > 0) {
      out.push(
        new GeoJsonLayer({
          id: `zone-water-${basemap}`,
          data: lyr.water,
          pickable: true,
          stroked: true,
          filled: true,
          lineWidthMinPixels: 1.5,
          getLineColor: [29, 78, 216, 230],
          getFillColor: isStreet ? [96, 165, 250, 190] : [59, 130, 246, 130],
        })
      );
    }

    // 3. Red: Restricted or Unsuitable Plantation Areas
    if (visibleLayers.restricted && restrictedFc.features.length > 0) {
      out.push(
        new GeoJsonLayer({
          id: `zone-restricted-${basemap}`,
          data: restrictedFc,
          pickable: true,
          stroked: true,
          filled: true,
          lineWidthMinPixels: 1.5,
          getLineColor: [220, 38, 38, 210],
          getFillColor: isStreet ? [248, 113, 113, 115] : [239, 68, 68, 85],
        })
      );
    }

    // 4. Dark Green: Proposed / Potential Open-Ground Plantation Patches
    if (visibleLayers.proposed_plantation && lyr.potential_areas) {
      out.push(
        new GeoJsonLayer({
          id: `zone-potential-${selectedOppId || 'none'}-${basemap}`,
          data: lyr.potential_areas,
          pickable: true,
          stroked: true,
          filled: true,
          lineWidthMinPixels: 2,
          getLineColor: (d) =>
            d.properties.opportunity_id === selectedOppId
              ? [255, 255, 255, 255]
              : [20, 83, 45, 240],
          getFillColor: isStreet ? [22, 101, 52, 135] : [20, 83, 45, 115],
        })
      );
    }

    // 5. Roads & Streets (with road boundary casing + hierarchical line weights) & Footpaths
    if (visibleLayers.roads && lyr.roads) {
      if (isStreet) {
        // Road boundary / curb casing in 2D street map
        out.push(
          new GeoJsonLayer({
            id: 'zone-roads-casing',
            data: lyr.roads,
            pickable: false,
            stroked: true,
            filled: false,
            lineWidthUnits: 'meters',
            getLineWidth: (d) => getRoadWidthMeters(d.properties.subtype) + 2.4,
            lineWidthMinPixels: 3,
            getLineColor: [100, 116, 139, 210],
          })
        );
      }
      out.push(
        new GeoJsonLayer({
          id: `zone-roads-${basemap}`,
          data: lyr.roads,
          pickable: true,
          stroked: true,
          filled: false,
          lineWidthUnits: 'meters',
          getLineWidth: (d) => getRoadWidthMeters(d.properties.subtype),
          lineWidthMinPixels: 1.5,
          getLineColor: isStreet ? [255, 255, 255, 245] : [245, 158, 11, 220],
        })
      );
    }
    if (visibleLayers.roads && lyr.footpaths && lyr.footpaths.features.length > 0) {
      out.push(
        new GeoJsonLayer({
          id: `zone-footpaths-${basemap}`,
          data: lyr.footpaths,
          pickable: true,
          stroked: true,
          filled: false,
          lineWidthUnits: 'meters',
          getLineWidth: 2.0,
          lineWidthMinPixels: 1.5,
          getLineColor: isStreet ? [100, 116, 139, 230] : [203, 213, 225, 220],
        })
      );
    }

    // 6. Grey: Buildings & Constructed Footprints
    if (visibleLayers.buildings && lyr.buildings) {
      out.push(
        new GeoJsonLayer({
          id: `zone-buildings-${basemap}`,
          data: lyr.buildings,
          pickable: true,
          stroked: true,
          filled: true,
          lineWidthMinPixels: 1,
          getLineColor: isStreet ? [71, 85, 105, 235] : [148, 163, 184, 220],
          getFillColor: isStreet ? [148, 163, 184, 200] : [100, 116, 139, 135],
        })
      );
    }

    // 7. Selected 250 m Grid Square Boundary
    if (lyr.boundary) {
      out.push(
        new GeoJsonLayer({
          id: `zone-boundary-${basemap}`,
          data: lyr.boundary,
          pickable: false,
          stroked: true,
          filled: false,
          lineWidthMinPixels: 2.5,
          getLineColor: isStreet ? [15, 23, 42, 235] : [255, 255, 255, 240],
        })
      );
    }

    // 8. After Simulation Layer (Dark Green Proposed Canopy Circles & Clickable Tree Markers)
    if (viewMode === 'after' && visibleLayers.proposed_plantation && simResult?.proposed_trees_geojson) {
      const circles = {
        type: 'FeatureCollection',
        features: simResult.proposed_trees_geojson.features.filter(
          (f) => f.properties.feature_type === 'canopy_circle'
        ),
      };
      const pts = simResult.proposed_trees_geojson.features.filter(
        (f) => f.properties.feature_type === 'tree_point'
      );

      out.push(
        new GeoJsonLayer({
          id: 'sim-canopy-circles',
          data: circles,
          pickable: false,
          stroked: true,
          filled: true,
          lineWidthMinPixels: 1.5,
          getLineColor: [20, 83, 45, 245],
          getFillColor: [20, 83, 45, 145],
        })
      );
      out.push(
        new ScatterplotLayer({
          id: `sim-tree-points-${selectedTreeMarker?.tree_index || 'none'}`,
          data: pts,
          pickable: true,
          filled: true,
          stroked: true,
          radiusUnits: 'meters',
          getRadius: (d) =>
            d.properties.tree_index === selectedTreeMarker?.tree_index ? 2.6 : 1.7,
          radiusMinPixels: 4,
          radiusMaxPixels: 9,
          getPosition: (d) => d.geometry.coordinates,
          getFillColor: [6, 95, 70, 255],
          getLineColor: (d) =>
            d.properties.tree_index === selectedTreeMarker?.tree_index
              ? [250, 204, 21, 255]
              : [255, 255, 255, 255],
          lineWidthMinPixels: 1.5,
          onClick: (info) => {
            if (info.object?.properties) {
              setSelectedTreeMarker({
                ...info.object.properties,
                coordinates: info.object.geometry.coordinates,
              });
            }
          },
        })
      );
    }

    // 9. Candidate Opportunity Markers (Dark Green / Yellow-Orange / Purple)
    if (filteredOpportunities.length > 0) {
      out.push(
        new ScatterplotLayer({
          id: `zone-opportunity-markers-${selectedOppId || 'none'}-${viewMode}`,
          data: filteredOpportunities,
          pickable: true,
          filled: true,
          stroked: true,
          radiusUnits: 'meters',
          getRadius: (d) => (d.opportunity_id === selectedOppId ? 8.5 : 6.2),
          radiusMinPixels: 6,
          radiusMaxPixels: 13,
          lineWidthMinPixels: 2,
          getPosition: (d) => d.coordinates,
          getFillColor: (d) => {
            if (d.opportunity_type === 'open_ground') return [20, 83, 45, 250];      // Dark Green
            if (d.opportunity_type === 'roadside') return [245, 158, 11, 250];        // Yellow/Orange
            return [147, 51, 234, 250];                                               // Purple
          },
          getLineColor: (d) =>
            d.opportunity_id === selectedOppId ? [255, 255, 255, 255] : [15, 23, 42, 240],
          onClick: (info) => {
            if (info.object?.opportunity_id) {
              handleSelectOpportunity(info.object);
            }
          },
        })
      );
    }

    return out;
  }, [
    workspace,
    derivedGeoLayers,
    basemap,
    visibleLayers,
    selectedOppId,
    viewMode,
    simResult,
    selectedTreeMarker,
    handleSelectOpportunity,
  ]);

  const zone = workspace?.zone;
  const raster = zone?.raster_metrics;
  const planner = zone?.planner;
  const wc = raster?.worldcover_pct;
  const existingVegPct = wc
    ? ((wc.tree_cover || 0) + (wc.shrub_grassland || 0) + (wc.cropland || 0)).toFixed(1)
    : '—';

  return (
    <div className="mzd-page">
      {/* Header */}
      <header className="mzd-header">
        <div className="mzd-header-left">
          <button
            type="button"
            className="mzd-back-btn"
            onClick={() => navigate('/mumbai-scenarios')}
          >
            <ArrowLeft size={14} />
            <span>Back to Plantation Planner</span>
          </button>
          <div className="mzd-title-wrap">
            <h1>
              Grid Square {zoneId}
              {zone ? ` — ${zone.locality_ref}` : passedSummary ? ` — ${passedSummary.locality_ref}` : ''}
            </h1>
            <p>
              Provisional 250 m × 250 m study square · Powai, Mumbai (not an official administrative boundary)
            </p>
          </div>
        </div>

        <div className="mzd-header-right">
          {simResult && (
            <>
              <span className="mzd-sim-pill">
                Simulated: {simResult.trees_placed} {simResult.species.common_name}
              </span>
              <button type="button" className="mzd-header-reset-btn" onClick={handleResetSimulation}>
                <RotateCcw size={12} /> Reset Simulation
              </button>
            </>
          )}
        </div>
      </header>

      {/* Main 70/30 Split */}
      <div className="mzd-workspace">
        {/* Left: Detailed Interactive Map (~70%) */}
        <div className="mzd-map-section" onMouseLeave={() => setHoverInfo(null)}>
          {loading && (
            <div className="mzd-map-overlay-msg">
              <div className="spinner" />
              <span>Loading spatial features for {zoneId}...</span>
            </div>
          )}
          {!loading && error && (
            <div className="mzd-map-overlay-msg">
              <span>{error}</span>
            </div>
          )}

          {/* Map & Color-Coded Layer Controls */}
          <div className="mzd-top-controls">
            <div className="mzd-controls-row">
              <div className="mzd-control-pill">
                <button
                  type="button"
                  className={`mzd-toggle-btn ${basemap === 'satellite' ? 'active' : ''}`}
                  onClick={() => setBasemap('satellite')}
                >
                  <Layers size={12} /> Satellite
                </button>
                <button
                  type="button"
                  className={`mzd-toggle-btn ${basemap === 'street' ? 'active' : ''}`}
                  onClick={() => setBasemap('street')}
                >
                  2D Street Map
                </button>
              </div>

              <div className="mzd-control-pill">
                <button
                  type="button"
                  className={`mzd-toggle-btn ${viewMode === 'before' ? 'active' : ''}`}
                  onClick={() => setViewMode('before')}
                >
                  Before
                </button>
                <button
                  type="button"
                  className={`mzd-toggle-btn ${viewMode === 'after' ? 'after-active' : ''}`}
                  onClick={() => setViewMode('after')}
                  disabled={!simResult}
                  title={!simResult ? 'Apply a simulation first to inspect the After view' : undefined}
                >
                  After (Simulated)
                </button>
              </div>
            </div>

            <div className="mzd-controls-row">
              <div className="mzd-control-pill">
                <LayerToggleButton
                  active={visibleLayers.existing_vegetation}
                  color="#22c55e"
                  label="Existing Veg"
                  onClick={() => toggleLayer('existing_vegetation')}
                />
                <LayerToggleButton
                  active={visibleLayers.proposed_plantation}
                  color="#14532d"
                  label="Proposed Sites"
                  onClick={() => toggleLayer('proposed_plantation')}
                />
                <LayerToggleButton
                  active={visibleLayers.buildings}
                  color="#64748b"
                  label="Buildings"
                  onClick={() => toggleLayer('buildings')}
                />
                <LayerToggleButton
                  active={visibleLayers.roads}
                  color="#94a3b8"
                  label="Roads & Paths"
                  onClick={() => toggleLayer('roads')}
                />
                <LayerToggleButton
                  active={visibleLayers.water}
                  color="#2563eb"
                  label="Water"
                  onClick={() => toggleLayer('water')}
                />
                <LayerToggleButton
                  active={visibleLayers.roadside_ops}
                  color="#f59e0b"
                  label="Roadside"
                  onClick={() => toggleLayer('roadside_ops')}
                />
                <LayerToggleButton
                  active={visibleLayers.vertical_ops}
                  color="#9333ea"
                  label="Vertical"
                  onClick={() => toggleLayer('vertical_ops')}
                />
                <LayerToggleButton
                  active={visibleLayers.restricted}
                  color="#ef4444"
                  label="Restricted"
                  onClick={() => toggleLayer('restricted')}
                />
              </div>
            </div>
          </div>

          {/* Zoom Controls */}
          <div className="mzd-zoom-controls">
            <button type="button" className="mzd-zoom-btn" onClick={handleZoomIn} title="Zoom in">
              <Plus size={16} />
            </button>
            <button type="button" className="mzd-zoom-btn" onClick={handleZoomOut} title="Zoom out">
              <Minus size={16} />
            </button>
            <button type="button" className="mzd-zoom-btn" onClick={handleResetView} title="Center on square">
              <Crosshair size={15} />
            </button>
          </div>

          <DeckGL
            viewState={viewState}
            onViewStateChange={({ viewState: next }) => setViewState(next)}
            controller={true}
            layers={layers}
            onHover={(info) => {
              if (!info.object) {
                setHoverInfo(null);
                return;
              }
              if (info.object.opportunity_id) {
                setHoverInfo({
                  x: info.x,
                  y: info.y,
                  title: info.object.label,
                  detail: `${info.object.recommended_type} · ~${info.object.available_area_m2} m² (${info.object.suitability_level})`,
                });
              } else if (info.object.properties) {
                const p = info.object.properties;
                if (p.feature_type === 'tree_point') {
                  setHoverInfo({
                    x: info.x,
                    y: info.y,
                    title: `Proposed ${p.species} #${p.tree_index}`,
                    detail: 'Click marker for species, coordinates & cost details',
                  });
                } else if (p.restricted_reason) {
                  setHoverInfo({
                    x: info.x,
                    y: info.y,
                    title: p.name || 'Restricted Area',
                    detail: p.restricted_reason,
                  });
                } else if (p.category) {
                  setHoverInfo({
                    x: info.x,
                    y: info.y,
                    title: p.name || p.category,
                    detail:
                      p.area_m2 > 0
                        ? `${p.subtype} · ${p.area_m2} m²`
                        : `${p.subtype} · ${p.length_m} m`,
                  });
                } else if (p.veg_type) {
                  setHoverInfo({
                    x: info.x,
                    y: info.y,
                    title: p.label,
                    detail: `${p.area_m2} m² inside square`,
                  });
                } else if (p.opportunity_id) {
                  setHoverInfo({
                    x: info.x,
                    y: info.y,
                    title: `Potential Open Area (${p.suitability_level})`,
                    detail: `~${p.usable_area_m2} m² usable (${p.raw_area_m2} m² mapped)`,
                  });
                } else {
                  setHoverInfo(null);
                }
              }
            }}
          >
            <Map mapStyle={basemap === 'satellite' ? SATELLITE_STYLE : STREET_STYLE} />
          </DeckGL>

          {hoverInfo && (
            <div
              className="mzd-tooltip"
              style={{ left: Math.min(hoverInfo.x + 12, 520), top: Math.max(hoverInfo.y - 10, 12) }}
            >
              <strong>{hoverInfo.title}</strong>
              <div>{hoverInfo.detail}</div>
            </div>
          )}

          {/* Color-Coded Legend */}
          <div className="mzd-map-legend">
            <div className="mzd-legend-head">
              <span className="mzd-legend-title">Map Layers Legend</span>
              <button
                type="button"
                className="mzd-legend-toggle"
                onClick={() => setLegendExpanded((v) => !v)}
              >
                {legendExpanded ? 'Hide' : 'Show'}
              </button>
            </div>
            {legendExpanded && (
              <div className="mzd-legend-grid">
                <span className="mzd-legend-item">
                  <span className="mzd-swatch" style={{ background: '#22c55e' }} /> Existing Trees &amp; Veg
                </span>
                <span className="mzd-legend-item">
                  <span className="mzd-swatch" style={{ background: '#14532d' }} /> Proposed Plantation
                </span>
                <span className="mzd-legend-item">
                  <span className="mzd-swatch" style={{ background: '#3b82f6' }} /> Water Bodies
                </span>
                <span className="mzd-legend-item">
                  <span className="mzd-swatch" style={{ background: '#94a3b8' }} /> Buildings / Constructed
                </span>
                <span className="mzd-legend-item">
                  <span className="mzd-dot" style={{ background: '#f59e0b' }} /> Roadside Opportunities
                </span>
                <span className="mzd-legend-item">
                  <span className="mzd-dot" style={{ background: '#9333ea' }} /> Vertical Greenery
                </span>
                <span className="mzd-legend-item">
                  <span className="mzd-swatch" style={{ background: '#ef4444' }} /> Restricted / Unsuitable
                </span>
              </div>
            )}
          </div>
        </div>

        {/* Right: Scrollable Information Panel (~30%) */}
        <aside className="mzd-info-section">
          {!workspace && !loading && (
            <p className="mzd-muted-note">{error || 'Unable to load grid square workspace.'}</p>
          )}

          {workspace && zone && (
            <>
              {/* Clicked Proposed Tree Marker Detail Card */}
              {selectedTreeMarker && simResult && (
                <div className="mzd-tree-detail-box">
                  <div className="mzd-tree-detail-head">
                    <span>
                      Proposed {selectedTreeMarker.species} (#{selectedTreeMarker.tree_index} of{' '}
                      {simResult.trees_placed})
                    </span>
                    <button
                      type="button"
                      className="mzd-close-mini"
                      onClick={() => setSelectedTreeMarker(null)}
                    >
                      Close
                    </button>
                  </div>
                  <p className="mzd-muted-note">
                    <strong>Location:</strong> {simResult.opportunity_label} (
                    {selectedTreeMarker.coordinates[1].toFixed(5)}°N,{' '}
                    {selectedTreeMarker.coordinates[0].toFixed(5)}°E)
                  </p>
                  <p className="mzd-muted-note">
                    <strong>Canopy &amp; Spacing:</strong> {simResult.species.canopy_spread_m} spread ·{' '}
                    {simResult.species.spacing_m2} m² spacing
                  </p>
                  <p className="mzd-muted-note">
                    <strong>Est. Cost (Per Unit / Total):</strong>{' '}
                    {formatINR(simResult.cost_estimation.cost_per_sapling_inr)} sapling ·{' '}
                    {formatINR(simResult.cost_estimation.year_1_total_inr)} Year-1 batch budget
                  </p>
                </div>
              )}

              {/* Selected Square Overview */}
              <section className="mzd-block">
                <h2 className="mzd-block-title">Selected Square Overview</h2>
                <div className="mzd-grid-2">
                  <div className="mzd-stat">
                    <span className="mzd-stat-lbl">Grid Square ID</span>
                    <span className="mzd-stat-val">{zone.zone_id}</span>
                  </div>
                  <div className="mzd-stat">
                    <span className="mzd-stat-lbl">Total Area</span>
                    <span className="mzd-stat-val">
                      {Math.round((zone.area_km2 || 0.0625) * 1_000_000).toLocaleString()} m²
                    </span>
                  </div>
                  <div className="mzd-stat">
                    <span className="mzd-stat-lbl">Est. Available Area</span>
                    <span className="mzd-stat-val">
                      ~{planner.estimated_available_area_m2.toLocaleString()} m²
                    </span>
                  </div>
                  <div className="mzd-stat">
                    <span className="mzd-stat-lbl">Est. Tree Capacity</span>
                    <span className="mzd-stat-val">
                      {planner.max_tree_capacity > 0
                        ? `~${planner.max_tree_capacity.toLocaleString()} trees`
                        : '0 direct trees'}
                    </span>
                  </div>
                  <div className="mzd-stat">
                    <span className="mzd-stat-lbl">Existing Tree Cover</span>
                    <span className="mzd-stat-val">{wc.tree_cover}%</span>
                  </div>
                  <div className="mzd-stat">
                    <span className="mzd-stat-lbl">Existing Vegetation</span>
                    <span className="mzd-stat-val">{existingVegPct}%</span>
                  </div>
                  <div className="mzd-stat">
                    <span className="mzd-stat-lbl">Average LST</span>
                    <span className="mzd-stat-val">{raster.lst_mean_c ?? '—'}°C</span>
                  </div>
                  <div className="mzd-stat">
                    <span className="mzd-stat-lbl">NDVI / NDBI / NDWI</span>
                    <span className="mzd-stat-val" style={{ fontSize: 11.5 }}>
                      {raster.ndvi_mean ?? '—'} / {raster.ndbi_mean ?? '—'} / {raster.ndwi_mean ?? '—'}
                    </span>
                  </div>
                </div>
                <p className="mzd-muted-note">
                  Location: Near {zone.locality_ref} ({zone.centroid_lat.toFixed(4)}°N,{' '}
                  {zone.centroid_lon.toFixed(4)}°E). Existing greenery is separated from potential
                  plantation space.
                </p>
              </section>

              {/* Plantation Opportunities */}
              <section className="mzd-block">
                <h2 className="mzd-block-title">
                  Plantation Opportunities ({workspace.opportunities.length})
                </h2>
                {workspace.opportunities.length === 0 ? (
                  <p className="mzd-muted-note">
                    No suitable plantation opportunities were identified inside this square from
                    current GIS and land-cover data (area may be water-covered, closed forest, or
                    fully occupied).
                  </p>
                ) : (
                  workspace.opportunities.map((opp) => (
                    <button
                      key={opp.opportunity_id}
                      type="button"
                      className={`mzd-opp-btn ${
                        opp.opportunity_id === selectedOppId ? 'selected' : ''
                      }`}
                      onClick={() => handleSelectOpportunity(opp)}
                    >
                      <span>
                        <strong>{opp.label}</strong>
                        <br />
                        <span style={{ fontSize: 11, color: '#475569' }}>
                          {opp.recommended_type} · ~{opp.available_area_m2} m²
                        </span>
                      </span>
                      <span
                        className={`mzd-suit-tag mzd-suit-${opp.suitability_level.toLowerCase()}`}
                      >
                        {opp.suitability_level}
                      </span>
                    </button>
                  ))
                )}
              </section>

              {/* Selected Opportunity Details & Simulator Popup Trigger */}
              {selectedOpportunity && (
                <>
                  <div className="mzd-sim-trigger-row">
                    <button
                      type="button"
                      className="mzd-sim-btn"
                      onClick={() => setIsSimModalOpen(true)}
                      disabled={maxSpeciesCapacity < 1}
                    >
                      <SlidersHorizontal size={14} />
                      <span>Simulate on Map (After View)</span>
                    </button>
                    {simResult && (
                      <button
                        type="button"
                        className="mzd-reset-btn"
                        onClick={handleResetSimulation}
                      >
                        Reset
                      </button>
                    )}
                  </div>

                  <AccordionSection
                    title={`Selected Location: ${selectedOpportunity.opportunity_id}`}
                    defaultOpen={true}
                  >
                    <div className="mzd-grid-2">
                      <div className="mzd-stat">
                        <span className="mzd-stat-lbl">Coordinates</span>
                        <span className="mzd-stat-val" style={{ fontSize: 11.5 }}>
                          {selectedOpportunity.coordinates[1].toFixed(5)}°N,{' '}
                          {selectedOpportunity.coordinates[0].toFixed(5)}°E
                        </span>
                      </div>
                      <div className="mzd-stat">
                        <span className="mzd-stat-lbl">Approx. Usable Area</span>
                        <span className="mzd-stat-val">
                          ~{selectedOpportunity.available_area_m2.toLocaleString()} m²
                        </span>
                      </div>
                      <div className="mzd-stat">
                        <span className="mzd-stat-lbl">Nearest Building / Road</span>
                        <span className="mzd-stat-val" style={{ fontSize: 11.5 }}>
                          {selectedOpportunity.nearest_building_m != null
                            ? `${selectedOpportunity.nearest_building_m} m`
                            : '—'}{' '}
                          /{' '}
                          {selectedOpportunity.nearest_road_m != null
                            ? `${selectedOpportunity.nearest_road_m} m`
                            : '—'}
                        </span>
                      </div>
                      <div className="mzd-stat">
                        <span className="mzd-stat-lbl">Existing Vegetation</span>
                        <span className="mzd-stat-val">
                          {selectedOpportunity.existing_vegetation_pct}%
                        </span>
                      </div>
                    </div>
                    <p className="mzd-muted-note">{selectedOpportunity.explanation}</p>
                    <div className="mzd-notice-box">{selectedOpportunity.verification_required}</div>
                  </AccordionSection>

                  <AccordionSection title="Recommended Tree & Plant Species" defaultOpen={true}>
                    {selectedOpportunity.recommended_species.map((sp) => (
                      <div
                        key={sp.species_id}
                        className={`mzd-species-card ${
                          sp.species_id === selectedSpecies?.species_id ? 'selected' : ''
                        }`}
                        onClick={() => setSelectedSpeciesId(sp.species_id)}
                      >
                        <img
                          src={sp.image_url}
                          alt={sp.common_name}
                          className="mzd-species-img"
                        />
                        <div className="mzd-species-info">
                          <div className="mzd-species-title">
                            {sp.common_name}{' '}
                            <span className="mzd-species-sci">({sp.scientific_name})</span>
                          </div>
                          <div>
                            Height: {sp.mature_height_m} · Canopy: {sp.canopy_spread_m}
                          </div>
                          <div>
                            Water: {sp.water_needs} · Maint: <strong>{sp.maintenance_level}</strong>
                          </div>
                          <div>{sp.reason}</div>
                        </div>
                      </div>
                    ))}
                  </AccordionSection>

                  {simResult && (
                    <AccordionSection title="Cost Estimation (INR Benchmark)" defaultOpen={false}>
                      <table className="mzd-cost-table">
                        <tbody>
                          <tr>
                            <td>Cost per sapling / unit</td>
                            <td>{formatINR(simResult.cost_estimation.cost_per_sapling_inr)}</td>
                          </tr>
                          <tr>
                            <td>Total sapling cost ({simResult.trees_placed} units)</td>
                            <td>{formatINR(simResult.cost_estimation.total_sapling_cost_inr)}</td>
                          </tr>
                          <tr>
                            <td>Planting &amp; labour cost</td>
                            <td>{formatINR(simResult.cost_estimation.planting_and_labour_cost_inr)}</td>
                          </tr>
                          <tr>
                            <td>Soil / media preparation</td>
                            <td>{formatINR(simResult.cost_estimation.soil_preparation_cost_inr)}</td>
                          </tr>
                          <tr>
                            <td>Initial Year-1 maintenance</td>
                            <td>{formatINR(simResult.cost_estimation.initial_maintenance_cost_inr)}</td>
                          </tr>
                          <tr className="total">
                            <td>Estimated Year-1 Budget</td>
                            <td>{formatINR(simResult.cost_estimation.year_1_total_inr)}</td>
                          </tr>
                          <tr>
                            <td>Recurring annual maintenance (Yr 2+)</td>
                            <td>
                              {formatINR(simResult.cost_estimation.recurring_annual_maintenance_inr)} / yr
                            </td>
                          </tr>
                          <tr className="total">
                            <td>Total 3-Year Indicative Budget</td>
                            <td>{formatINR(simResult.cost_estimation.total_estimated_3yr_budget_inr)}</td>
                          </tr>
                        </tbody>
                      </table>
                      <p className="mzd-muted-note">
                        <strong>Source &amp; Date:</strong> {simResult.cost_estimation.rate_source} (
                        {simResult.cost_estimation.reference_date}).
                      </p>
                      <p className="mzd-muted-note">{simResult.cost_estimation.assumptions}</p>
                    </AccordionSection>
                  )}

                  {simResult && (
                    <AccordionSection title="Environmental Benefits (Simulated)" defaultOpen={true}>
                      <div className="mzd-grid-2">
                        <div className="mzd-stat">
                          <span className="mzd-stat-lbl">Existing Green Cover</span>
                          <span className="mzd-stat-val">
                            {simResult.before_after.existing_green_pct}%
                          </span>
                        </div>
                        <div className="mzd-stat">
                          <span className="mzd-stat-lbl">Proposed Additional</span>
                          <span className="mzd-stat-val" style={{ color: '#15803d' }}>
                            +{simResult.before_after.proposed_additional_green_pct}%
                          </span>
                        </div>
                        <div className="mzd-stat">
                          <span className="mzd-stat-lbl">Simulated Green Cover</span>
                          <span className="mzd-stat-val">
                            {simResult.before_after.after_green_pct}%
                          </span>
                        </div>
                        <div className="mzd-stat">
                          <span className="mzd-stat-lbl">Potential Shade Area</span>
                          <span className="mzd-stat-val">
                            ~{simResult.before_after.shade_benefit_m2.toLocaleString()} m²
                          </span>
                        </div>
                      </div>
                      <p className="mzd-muted-note">{simResult.before_after.temperature_note}</p>
                      <div className="mzd-notice-box">{simResult.simulation_notice}</div>
                    </AccordionSection>
                  )}
                </>
              )}

              {/* Data Limitations */}
              <AccordionSection title="Data Sources & Limitations" defaultOpen={false}>
                <ul className="mzd-muted-note" style={{ paddingLeft: 16, margin: 0 }}>
                  {workspace.data_limitations.map((lim, i) => (
                    <li key={i}>{lim}</li>
                  ))}
                </ul>
              </AccordionSection>
            </>
          )}
        </aside>
      </div>

      {/* Plantation Simulator Popup Modal */}
      {isSimModalOpen && selectedOpportunity && (
        <div
          className="mzd-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-labelledby="mzd-sim-modal-title"
          onClick={() => setIsSimModalOpen(false)}
        >
          <div className="mzd-modal" onClick={(e) => e.stopPropagation()}>
            <div className="mzd-modal-header">
              <div>
                <h2 id="mzd-sim-modal-title">
                  Plantation Simulator — {zoneId} ({selectedOpportunity.label})
                </h2>
                <p>
                  Configure species and quantity to preview spatial capacity, budget, and canopy coverage before applying to the map.
                </p>
              </div>
              <button
                type="button"
                className="mzd-modal-close"
                onClick={() => setIsSimModalOpen(false)}
                aria-label="Close simulator"
              >
                <X size={16} />
              </button>
            </div>

            <div className="mzd-modal-body">
              <div className="mzd-modal-grid">
                <div className="mzd-form-row">
                  <label htmlFor="mzd-modal-species">Tree / Plant Species</label>
                  <select
                    id="mzd-modal-species"
                    className="mzd-select"
                    value={selectedSpecies?.species_id || ''}
                    onChange={(e) => setSelectedSpeciesId(e.target.value)}
                  >
                    {selectedOpportunity.recommended_species.map((sp) => (
                      <option key={sp.species_id} value={sp.species_id}>
                        {sp.common_name} ({sp.spacing_m2} m² spacing)
                      </option>
                    ))}
                  </select>
                </div>

                <div className="mzd-form-row">
                  <label htmlFor="mzd-modal-qty">
                    Number of Trees / Units (Max capacity: {maxSpeciesCapacity})
                  </label>
                  <input
                    id="mzd-modal-qty"
                    type="number"
                    min="1"
                    max={Math.max(1, maxSpeciesCapacity)}
                    step="1"
                    className="mzd-input"
                    value={treeQtyInput}
                    onChange={(e) => setTreeQtyInput(e.target.value)}
                  />
                  <input
                    type="range"
                    min="1"
                    max={Math.max(1, maxSpeciesCapacity)}
                    step="1"
                    className="mzd-range"
                    value={Math.min(
                      Math.max(1, parseInt(treeQtyInput, 10) || 1),
                      Math.max(1, maxSpeciesCapacity)
                    )}
                    onChange={(e) => setTreeQtyInput(e.target.value)}
                  />
                </div>
              </div>

              {selectedSpecies && (
                <div className="mzd-species-card" style={{ cursor: 'default' }}>
                  <img
                    src={selectedSpecies.image_url}
                    alt={selectedSpecies.common_name}
                    className="mzd-species-img"
                  />
                  <div className="mzd-species-info">
                    <div className="mzd-species-title">
                      {selectedSpecies.common_name}{' '}
                      <span className="mzd-species-sci">({selectedSpecies.scientific_name})</span>
                    </div>
                    <div>
                      Height: {selectedSpecies.mature_height_m} · Canopy: {selectedSpecies.canopy_spread_m} · Maint:{' '}
                      <strong>{selectedSpecies.maintenance_level}</strong>
                    </div>
                    <div>{selectedSpecies.root_notes}</div>
                  </div>
                </div>
              )}

              <div className="mzd-grid-2">
                <div className="mzd-stat">
                  <span className="mzd-stat-lbl">Maximum Capacity</span>
                  <span className="mzd-stat-val">{maxSpeciesCapacity} units</span>
                </div>
                <div className="mzd-stat">
                  <span className="mzd-stat-lbl">Required / Available Area</span>
                  <span className="mzd-stat-val">
                    {selectedSpecies
                      ? `${((parseInt(treeQtyInput, 10) || 0) * selectedSpecies.spacing_m2).toLocaleString()} m²`
                      : '—'}{' '}
                    / ~{selectedOpportunity.available_area_m2.toLocaleString()} m²
                  </span>
                </div>
              </div>

              {activeSimError && <div className="mzd-error-text">{activeSimError}</div>}

              {previewLoading && (
                <p className="mzd-muted-note">Calculating cost and canopy projection...</p>
              )}

              {activePreviewSim && !activeSimError && (
                <div className="mzd-modal-preview-card">
                  <div className="mzd-grid-2">
                    <div className="mzd-stat">
                      <span className="mzd-stat-lbl">Year-1 Plantation Cost</span>
                      <span className="mzd-stat-val">
                        {formatINR(activePreviewSim.cost_estimation.year_1_total_inr)}
                      </span>
                    </div>
                    <div className="mzd-stat">
                      <span className="mzd-stat-lbl">3-Year Maintenance Budget</span>
                      <span className="mzd-stat-val">
                        {formatINR(activePreviewSim.cost_estimation.total_estimated_3yr_budget_inr)}
                      </span>
                    </div>
                    <div className="mzd-stat">
                      <span className="mzd-stat-lbl">Projected Green Coverage</span>
                      <span className="mzd-stat-val" style={{ color: '#15803d' }}>
                        {activePreviewSim.before_after.existing_green_pct}% →{' '}
                        {activePreviewSim.before_after.after_green_pct}% (+
                        {activePreviewSim.before_after.proposed_additional_green_pct}%)
                      </span>
                    </div>
                    <div className="mzd-stat">
                      <span className="mzd-stat-lbl">Estimated Shade Benefit</span>
                      <span className="mzd-stat-val">
                        ~{activePreviewSim.before_after.shade_benefit_m2.toLocaleString()} m²
                      </span>
                    </div>
                  </div>
                  <p className="mzd-muted-note">{activePreviewSim.before_after.temperature_note}</p>
                  <p className="mzd-muted-note" style={{ fontSize: 11 }}>
                    {activePreviewSim.cost_estimation.rate_source}
                  </p>
                </div>
              )}
            </div>

            <div className="mzd-modal-footer">
              {simResult && (
                <button
                  type="button"
                  className="mzd-reset-btn"
                  onClick={() => {
                    handleResetSimulation();
                    setIsSimModalOpen(false);
                  }}
                >
                  Reset Simulation
                </button>
              )}
              <button
                type="button"
                className="mzd-reset-btn"
                onClick={() => setIsSimModalOpen(false)}
              >
                Cancel
              </button>
              <button
                type="button"
                className="mzd-sim-btn"
                style={{ flex: 'none', minWidth: 160 }}
                onClick={handleApplySimulation}
                disabled={!activePreviewSim || !!activeSimError || previewLoading}
              >
                Apply Simulation
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function LayerToggleButton({ active, color, label, onClick }) {
  return (
    <button
      type="button"
      className={`mzd-toggle-btn ${active ? 'layer-on' : 'layer-off'}`}
      onClick={onClick}
      aria-pressed={active}
    >
      <span className="mzd-layer-dot" style={{ background: color, opacity: active ? 1 : 0.35 }} />
      <span>{label}</span>
    </button>
  );
}
