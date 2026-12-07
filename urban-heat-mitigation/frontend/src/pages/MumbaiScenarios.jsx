import { useState, useEffect, useMemo, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import DeckGL from '@deck.gl/react';
import { GeoJsonLayer } from '@deck.gl/layers';
import { FlyToInterpolator } from '@deck.gl/core';
import Map from 'react-map-gl/maplibre';
import { Search, Plus, Minus, Crosshair, Layers, Info } from 'lucide-react';
import 'maplibre-gl/dist/maplibre-gl.css';
import { API_BASE } from '../api';
import './MumbaiScenarios.css';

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

const STREET_STYLE = {
  version: 8,
  sources: {
    'osm-tiles': {
      type: 'raster',
      tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],
      tileSize: 256,
      attribution: '&copy; OpenStreetMap contributors',
      maxzoom: 19,
    },
  },
  layers: [{ id: 'osm-tiles-layer', type: 'raster', source: 'osm-tiles' }],
};

const POWAI_DEFAULT_VIEW = {
  longitude: 72.904,
  latitude: 19.123,
  zoom: 13.3,
  pitch: 0,
  bearing: 0,
};

function getZoneFillColor(props, layerMode, highlightedIds) {
  const zid = props?.zone_id;
  const isHighlighted = highlightedIds.has(zid);

  if (layerMode === 'heat') {
    const lst = props?.lst_mean_c;
    if (lst == null) return [100, 116, 139, 90];
    if (lst >= 43) return [220, 38, 38, isHighlighted ? 200 : 145];
    if (lst >= 40) return [249, 115, 22, isHighlighted ? 200 : 135];
    if (lst >= 37.5) return [234, 179, 8, isHighlighted ? 200 : 125];
    return [34, 197, 94, isHighlighted ? 190 : 115];
  }

  if (layerMode === 'vegetation') {
    const ndvi = props?.ndvi_mean;
    if (ndvi == null) return [100, 116, 139, 90];
    if (ndvi >= 0.45) return [21, 128, 61, isHighlighted ? 200 : 145];
    if (ndvi >= 0.30) return [34, 197, 94, isHighlighted ? 195 : 130];
    if (ndvi >= 0.20) return [234, 179, 8, isHighlighted ? 195 : 130];
    return [220, 38, 38, isHighlighted ? 200 : 140];
  }

  // Default: Plantation Suitability (Green / Yellow / Red-Grey)
  const level = props?.suitability_level;
  const alpha = isHighlighted ? 195 : 115;
  if (level === 'High') return [22, 163, 74, alpha];       // Green
  if (level === 'Moderate') return [234, 179, 8, alpha];   // Yellow
  // Low: Occupied / Water / Dense Canopy -> Red / Grey
  if ((props?.water_feature_pct || 0) >= 40 || (props?.wc_tree_pct || 0) >= 75) {
    return [100, 116, 139, isHighlighted ? 185 : 105];     // Grey (water/forest)
  }
  return [220, 38, 38, isHighlighted ? 185 : 105];         // Red (occupied/unsuitable)
}

function formatSurroundingsBrief(props) {
  const parts = [];
  if (props?.nearest_road_m != null) parts.push(`Road ~${Math.round(props.nearest_road_m)} m`);
  if (props?.building_count > 0) parts.push(`${props.building_count} buildings`);
  if (props?.nearest_water_m != null && props.nearest_water_m <= 400) {
    parts.push(`Water ~${Math.round(props.nearest_water_m)} m`);
  }
  if (props?.nearby_open_spaces && props.nearby_open_spaces.length > 0) {
    parts.push(props.nearby_open_spaces[0]);
  }
  return parts.length > 0 ? parts.join(' · ') : 'Mapped residential/mixed area';
}

export default function MumbaiScenarios() {
  const navigate = useNavigate();
  const [studyArea, setStudyArea] = useState('powai_mumbai');
  const [treeInput, setTreeInput] = useState('');
  const [inputError, setInputError] = useState(null);

  const [zonesGeoJson, setZonesGeoJson] = useState(null);
  const [loadingMap, setLoadingMap] = useState(true);
  const [mapError, setMapError] = useState(null);

  const [basemap, setBasemap] = useState('satellite'); // Satellite initially
  const [layerMode, setLayerMode] = useState('suitability'); // 'suitability' | 'heat' | 'vegetation'
  const [viewState, setViewState] = useState(POWAI_DEFAULT_VIEW);

  const [hoverInfo, setHoverInfo] = useState(null);
  const [selectedZone, setSelectedZone] = useState(null);
  const [loadingZone, setLoadingZone] = useState(false);

  const [bestSpotResult, setBestSpotResult] = useState(null);
  const [findingSpot, setFindingSpot] = useState(false);

  // Load all Powai grid zones on initial page load
  useEffect(() => {
    let cancelled = false;
    fetch(`${API_BASE}/api/v1/mumbai-scenarios/zones`)
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json();
      })
      .then((data) => {
        if (!cancelled) {
          setZonesGeoJson(data.geojson);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          console.error('Failed to load Powai zones:', err);
          setMapError('Unable to load Powai spatial grid from backend.');
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingMap(false);
      });

    return () => {
      cancelled = true;
    };
  }, []);

  const fetchZoneDetail = useCallback((zoneId, zoomTo = false) => {
    setLoadingZone(true);
    fetch(`${API_BASE}/api/v1/mumbai-scenarios/zones/${zoneId}`)
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json();
      })
      .then((data) => {
        setSelectedZone(data);
        if (zoomTo && data.centroid_lon && data.centroid_lat) {
          setViewState((prev) => ({
            ...prev,
            longitude: data.centroid_lon,
            latitude: data.centroid_lat,
            zoom: Math.max(prev.zoom, 15.2),
            transitionDuration: 750,
            transitionInterpolator: new FlyToInterpolator(),
          }));
        }
      })
      .catch((err) => {
        console.error('Failed to fetch zone detail:', err);
      })
      .finally(() => {
        setLoadingZone(false);
      });
  }, []);

  const handleFindBestSpot = useCallback(
    (e) => {
      e.preventDefault();
      setInputError(null);
      const trimmed = treeInput.trim();
      if (!/^\d+$/.test(trimmed) || parseInt(trimmed, 10) <= 0) {
        setInputError('Please enter a positive whole number of trees (e.g. 50).');
        return;
      }

      const treesCount = parseInt(trimmed, 10);
      setFindingSpot(true);
      fetch(`${API_BASE}/api/v1/mumbai-scenarios/find-best-spot?trees=${treesCount}`)
        .then((res) => {
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          return res.json();
        })
        .then((data) => {
          setBestSpotResult(data);
          if (data.zoom_target) {
            setViewState((prev) => ({
              ...prev,
              longitude: data.zoom_target.longitude,
              latitude: data.zoom_target.latitude,
              zoom: data.zoom_target.zoom || 15.3,
              transitionDuration: 900,
              transitionInterpolator: new FlyToInterpolator(),
            }));
          }
          if (data.primary_zone_id) {
            fetchZoneDetail(data.primary_zone_id, false);
          }
        })
        .catch((err) => {
          console.error('Find Best Spot failed:', err);
          setInputError('Could not complete suitability search. Please verify backend connection.');
        })
        .finally(() => {
          setFindingSpot(false);
        });
    },
    [treeInput, fetchZoneDetail]
  );

  const handleClearSearch = useCallback(() => {
    setTreeInput('');
    setInputError(null);
    setBestSpotResult(null);
    setViewState({
      ...POWAI_DEFAULT_VIEW,
      transitionDuration: 700,
      transitionInterpolator: new FlyToInterpolator(),
    });
  }, []);

  const handleZoomIn = () =>
    setViewState((v) => ({
      ...v,
      zoom: Math.min(18, v.zoom + 0.8),
      transitionDuration: 250,
      transitionInterpolator: new FlyToInterpolator(),
    }));

  const handleZoomOut = () =>
    setViewState((v) => ({
      ...v,
      zoom: Math.max(11, v.zoom - 0.8),
      transitionDuration: 250,
      transitionInterpolator: new FlyToInterpolator(),
    }));

  const handleResetView = () =>
    setViewState({
      ...POWAI_DEFAULT_VIEW,
      transitionDuration: 600,
      transitionInterpolator: new FlyToInterpolator(),
    });

  const highlightedIds = useMemo(() => {
    const ids = new Set();
    if (selectedZone?.zone_id) ids.add(selectedZone.zone_id);
    if (bestSpotResult?.selected_zones) {
      bestSpotResult.selected_zones.forEach((z) => ids.add(z.zone_id));
    }
    return ids;
  }, [selectedZone, bestSpotResult]);

  const layers = useMemo(() => {
    if (!zonesGeoJson) return [];
    const highlightedArr = Array.from(highlightedIds).join(',');
    return [
      new GeoJsonLayer({
        id: `powai-planner-grid-${layerMode}-${highlightedArr}`,
        data: zonesGeoJson,
        pickable: true,
        stroked: true,
        filled: true,
        lineWidthMinPixels: 1,
        getLineWidth: (d) => (highlightedIds.has(d.properties.zone_id) ? 3 : 1),
        getLineColor: (d) =>
          highlightedIds.has(d.properties.zone_id)
            ? [255, 255, 255, 255]
            : [255, 255, 255, 110],
        getFillColor: (d) => getZoneFillColor(d.properties, layerMode, highlightedIds),
        onHover: (info) => {
          if (info.object) {
            setHoverInfo({
              x: info.x,
              y: info.y,
              props: info.object.properties,
            });
          } else {
            setHoverInfo(null);
          }
        },
        onClick: (info) => {
          if (info.object?.properties?.zone_id) {
            navigate(`/mumbai-scenarios/zone/${info.object.properties.zone_id}`, {
              state: {
                zoneSummary: info.object.properties,
                geometry: info.object.geometry,
              },
            });
          }
        },
      }),
    ];
  }, [zonesGeoJson, layerMode, highlightedIds, navigate]);

  const activeMapStyle = basemap === 'satellite' ? SATELLITE_STYLE : STREET_STYLE;

  const planner = selectedZone?.planner;
  const raster = selectedZone?.raster_metrics;
  const osm = selectedZone?.osm_metrics;
  const surr = selectedZone?.surroundings;

  return (
    <div className="ms-planner-page">
      {/* Header & User Input Section */}
      <header className="ms-planner-header">
        <div className="ms-planner-title">
          <h1>Mumbai Scenarios – Plantation Planner</h1>
          <p>Explore potential green spaces and find suitable locations for plantation in Powai.</p>
        </div>

        <form className="ms-planner-controls" onSubmit={handleFindBestSpot} noValidate>
          <div className="ms-field">
            <label htmlFor="ms-study-area">Study Area</label>
            <select
              id="ms-study-area"
              className="ms-select"
              value={studyArea}
              onChange={(e) => setStudyArea(e.target.value)}
            >
              <option value="powai_mumbai">Powai, Mumbai (Provisional 250 m Grid)</option>
            </select>
          </div>

          <div className="ms-field">
            <label htmlFor="ms-tree-count">Enter Number of Trees</label>
            <input
              id="ms-tree-count"
              type="number"
              min="1"
              step="1"
              className="ms-input"
              placeholder="e.g. 50"
              value={treeInput}
              onChange={(e) => {
                setTreeInput(e.target.value);
                if (inputError) setInputError(null);
              }}
            />
          </div>

          <button type="submit" className="ms-btn-primary" disabled={findingSpot || loadingMap}>
            <Search size={14} />
            <span>{findingSpot ? 'Analyzing...' : 'Find Best Spot'}</span>
          </button>

          {bestSpotResult && (
            <button type="button" className="ms-btn-secondary" onClick={handleClearSearch}>
              Reset
            </button>
          )}

          {inputError && <div className="ms-input-error">{inputError}</div>}
        </form>
      </header>

      {/* Main Content: Interactive Map + Right-Side Details Panel */}
      <div className="ms-planner-body">
        <div className="ms-map-card" onMouseLeave={() => setHoverInfo(null)}>
          {loadingMap && (
            <div className="ms-map-status">
              <div className="spinner" />
              <span>Loading Powai spatial grid...</span>
            </div>
          )}
          {!loadingMap && mapError && (
            <div className="ms-map-status">
              <span>{mapError}</span>
            </div>
          )}

          {/* Simple Layer & Basemap Controls */}
          <div className="ms-map-toolbar">
            <div className="ms-segmented">
              <button
                type="button"
                className={`ms-seg-btn ${layerMode === 'suitability' ? 'active' : ''}`}
                onClick={() => setLayerMode('suitability')}
              >
                Suitability
              </button>
              <button
                type="button"
                className={`ms-seg-btn ${layerMode === 'heat' ? 'active' : ''}`}
                onClick={() => setLayerMode('heat')}
              >
                Heat (LST)
              </button>
              <button
                type="button"
                className={`ms-seg-btn ${layerMode === 'vegetation' ? 'active' : ''}`}
                onClick={() => setLayerMode('vegetation')}
              >
                Vegetation (NDVI)
              </button>
            </div>

            <div className="ms-segmented">
              <button
                type="button"
                className={`ms-seg-btn ${basemap === 'satellite' ? 'active' : ''}`}
                onClick={() => setBasemap('satellite')}
              >
                <Layers size={13} /> Satellite
              </button>
              <button
                type="button"
                className={`ms-seg-btn ${basemap === 'street' ? 'active' : ''}`}
                onClick={() => setBasemap('street')}
              >
                Street Map
              </button>
            </div>
          </div>

          {/* Basic Map Zoom Controls */}
          <div className="ms-zoom-controls" aria-label="Map zoom controls">
            <button type="button" className="ms-zoom-btn" onClick={handleZoomIn} title="Zoom in">
              <Plus size={16} />
            </button>
            <button type="button" className="ms-zoom-btn" onClick={handleZoomOut} title="Zoom out">
              <Minus size={16} />
            </button>
            <button type="button" className="ms-zoom-btn" onClick={handleResetView} title="Reset Powai view">
              <Crosshair size={15} />
            </button>
          </div>

          <DeckGL
            viewState={viewState}
            onViewStateChange={({ viewState: next }) => setViewState(next)}
            controller={true}
            layers={layers}
          >
            <Map mapStyle={activeMapStyle} />
          </DeckGL>

          {/* Small Minimal Hover Tooltip */}
          {hoverInfo && hoverInfo.props && (
            <div
              className="ms-hover-tooltip"
              style={{
                left: Math.min(hoverInfo.x + 14, 520),
                top: Math.max(hoverInfo.y - 12, 12),
              }}
            >
              <div className="ms-hover-title">{hoverInfo.props.zone_id}</div>
              <div className="ms-hover-meta">
                Approx. area:{' '}
                {hoverInfo.props.estimated_available_area_m2 > 0
                  ? `~${hoverInfo.props.estimated_available_area_m2.toLocaleString()} m²`
                  : 'Limited (< 300 m²)'}
              </div>
              <div className="ms-hover-meta">
                Suitability: <strong>{hoverInfo.props.suitability_level}</strong>
              </div>
              <div className="ms-hover-meta">{formatSurroundingsBrief(hoverInfo.props)}</div>
            </div>
          )}

          {/* Small Simple Legend */}
          <div className="ms-simple-legend">
            <div className="ms-legend-heading">
              {layerMode === 'suitability' && 'Plantation Suitability (~250 m Grid)'}
              {layerMode === 'heat' && 'Mean Land Surface Temp (LST)'}
              {layerMode === 'vegetation' && 'Vegetation Cover (NDVI)'}
            </div>
            {layerMode === 'suitability' && (
              <>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(22, 163, 74, 0.8)' }} />
                  <span>Green: Potentially suitable for plantation</span>
                </div>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(234, 179, 8, 0.8)' }} />
                  <span>Yellow: Suitable with certain limitations</span>
                </div>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(148, 163, 184, 0.85)' }} />
                  <span>Red / Grey: Occupied, restricted or unsuitable</span>
                </div>
              </>
            )}
            {layerMode === 'heat' && (
              <>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(220, 38, 38, 0.85)' }} />
                  <span>43°C+ · Very High Heat</span>
                </div>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(249, 115, 22, 0.85)' }} />
                  <span>40–43°C · High Heat</span>
                </div>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(234, 179, 8, 0.85)' }} />
                  <span>37.5–40°C · Moderate</span>
                </div>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(34, 197, 94, 0.85)' }} />
                  <span>&lt; 37.5°C · Cooler</span>
                </div>
              </>
            )}
            {layerMode === 'vegetation' && (
              <>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(21, 128, 61, 0.85)' }} />
                  <span>≥ 0.45 · Dense Canopy</span>
                </div>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(34, 197, 94, 0.85)' }} />
                  <span>0.30–0.45 · Moderate Vegetation</span>
                </div>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(234, 179, 8, 0.85)' }} />
                  <span>0.20–0.30 · Sparse Vegetation</span>
                </div>
                <div className="ms-legend-row">
                  <span className="ms-legend-box" style={{ background: 'rgba(220, 38, 38, 0.85)' }} />
                  <span>&lt; 0.20 · Low / Built-up</span>
                </div>
              </>
            )}
          </div>
        </div>

        {/* Right-Side Details Panel */}
        <aside className="ms-details-panel">
          {/* Find Best Spot Results Summary */}
          {bestSpotResult && (
            <section className="ms-planner-result-box">
              <div className="ms-planner-result-title">
                Planner Result — {bestSpotResult.trees_requested.toLocaleString()} Trees Requested
              </div>
              {bestSpotResult.status === 'no_suitable_location' ? (
                <p className="ms-planner-result-text">{bestSpotResult.message}</p>
              ) : (
                <>
                  <p className="ms-planner-result-text">{bestSpotResult.summary_explanation}</p>
                  {bestSpotResult.selected_zones && bestSpotResult.selected_zones.length > 0 && (
                    <div className="ms-alloc-list">
                      {bestSpotResult.selected_zones.map((z) => (
                        <button
                          key={z.zone_id}
                          type="button"
                          className="ms-alloc-btn"
                          onClick={() => fetchZoneDetail(z.zone_id, true)}
                        >
                          <span>
                            <strong>{z.zone_id}</strong> ({z.locality_ref})
                          </span>
                          <span>
                            {z.allocated_trees} / ~{z.planner.max_tree_capacity} trees
                          </span>
                        </button>
                      ))}
                    </div>
                  )}
                  <p className="ms-planner-result-text" style={{ fontSize: 11.5, color: '#334155' }}>
                    {bestSpotResult.limitations}
                  </p>
                </>
              )}

              {bestSpotResult.alternative_zones && bestSpotResult.alternative_zones.length > 0 && (
                <div>
                  <div className="ms-section-heading" style={{ marginBottom: 5 }}>
                    Alternative Suitable Locations
                  </div>
                  <div className="ms-alloc-list">
                    {bestSpotResult.alternative_zones.map((alt) => (
                      <button
                        key={alt.zone_id}
                        type="button"
                        className="ms-alt-btn"
                        onClick={() => fetchZoneDetail(alt.zone_id, true)}
                      >
                        <span>
                          <strong>{alt.zone_id}</strong> · {alt.locality_ref}
                        </span>
                        <span>
                          ~{alt.planner.estimated_available_area_m2.toLocaleString()} m² (~{alt.planner.max_tree_capacity} trees)
                        </span>
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </section>
          )}

          {!selectedZone && !loadingZone && (
            <div className="ms-empty-state">
              <Info size={24} color="#64748b" />
              <p>Select a potential green space on the map to view its details.</p>
              <p className="ms-empty-note">
                Or enter a tree count above and click <strong>Find Best Spot</strong>. Zones are provisional ~250 m study cells; green indicates potential open ground pending field verification.
              </p>
            </div>
          )}

          {loadingZone && (
            <div className="ms-empty-state">
              <p>Loading zone details...</p>
            </div>
          )}

          {selectedZone && !loadingZone && (
            <>
              {/* Selected Location */}
              <section className="ms-section">
                <div className="ms-location-header">
                  <div>
                    <h2>{selectedZone.zone_id}</h2>
                    <div className="ms-location-sub">
                      Near {selectedZone.locality_ref} (Provisional 250 m zone — not an official boundary)
                    </div>
                  </div>
                  <span
                    className={`ms-suit-pill ms-suit-${planner.suitability_level.toLowerCase()}`}
                  >
                    {planner.suitability_level} Suitability
                  </span>
                </div>

                <div>
                  <button
                    type="button"
                    className="ms-btn-primary"
                    style={{ width: '100%', justifyContent: 'center' }}
                    onClick={() => navigate(`/mumbai-scenarios/zone/${selectedZone.zone_id}`)}
                  >
                    Open Individual Square Dashboard →
                  </button>
                </div>

                <div className="ms-kv-grid">
                  <div className="ms-kv-box">
                    <span className="ms-kv-label">Approx. Available Area</span>
                    <span className="ms-kv-val">
                      {planner.estimated_available_area_m2 > 0
                        ? `~${planner.estimated_available_area_m2.toLocaleString()} m²`
                        : '0 m² (Limited)'}
                    </span>
                  </div>
                  <div className="ms-kv-box">
                    <span className="ms-kv-label">Est. Tree Capacity</span>
                    <span className="ms-kv-val">
                      {planner.max_tree_capacity > 0
                        ? `Up to ~${planner.max_tree_capacity.toLocaleString()} trees`
                        : 'Not suited for trees'}
                    </span>
                  </div>
                  <div className="ms-kv-box">
                    <span className="ms-kv-label">Average LST</span>
                    <span className="ms-kv-val">{raster.lst_mean_c ?? '—'}°C</span>
                  </div>
                  <div className="ms-kv-box">
                    <span className="ms-kv-label">NDVI / NDBI / NDWI</span>
                    <span className="ms-kv-val" style={{ fontSize: 12.5 }}>
                      {raster.ndvi_mean ?? '—'} / {raster.ndbi_mean ?? '—'} / {raster.ndwi_mean ?? '—'}
                    </span>
                  </div>
                </div>

                <p className="ms-surroundings-text">
                  <strong>Existing Land Cover (10 m ESA WorldCover):</strong> Tree{' '}
                  {raster.worldcover_pct.tree_cover}%, Grass/Shrub{' '}
                  {raster.worldcover_pct.shrub_grassland}%, Cropland/Open{' '}
                  {raster.worldcover_pct.cropland}%, Bare {raster.worldcover_pct.bare_sparse}%, Built-up{' '}
                  {raster.worldcover_pct.built_up}%, Water {raster.worldcover_pct.water}%.
                </p>

                <p className="ms-surroundings-text">
                  <strong>Nearby Surroundings (OSM):</strong> {osm.building_count} buildings (
                  {osm.building_footprint_pct}% footprint
                  {surr.nearest_building_m != null ? `, nearest ~${surr.nearest_building_m} m` : ''}),{' '}
                  {osm.road_length_m} m roads
                  {surr.nearest_road_m != null
                    ? ` (nearest ${surr.nearest_road_label} ~${surr.nearest_road_m} m)`
                    : ''}
                  {surr.nearest_water_m != null
                    ? `, nearest water (~${surr.nearest_water_m} m)`
                    : ''}
                  {surr.nearby_open_spaces?.length > 0
                    ? `. Open spaces nearby: ${surr.nearby_open_spaces.join(', ')}`
                    : ''}
                  .
                </p>
                <p className="ms-surroundings-text" style={{ fontSize: 11, color: '#64748b' }}>
                  Area method: {planner.available_area_note} ({planner.tree_spacing_assumption}).
                </p>
              </section>

              {/* Why is this location suitable or unsuitable? */}
              <section className="ms-section">
                <h3 className="ms-section-heading">Why is this location suitable or unsuitable?</h3>
                <ul className="ms-reason-list">
                  {planner.reasons.map((reason, idx) => (
                    <li key={idx}>{reason}</li>
                  ))}
                </ul>
              </section>

              {/* Plantation Recommendations */}
              <section className="ms-section">
                <h3 className="ms-section-heading">Plantation Recommendations</h3>
                <p className="ms-surroundings-text">
                  <strong>Approach:</strong> {planner.species_recommendations.planting_mode}
                </p>
                {planner.species_recommendations.alternative_note && (
                  <p className="ms-surroundings-text" style={{ color: '#92400e' }}>
                    {planner.species_recommendations.alternative_note}
                  </p>
                )}

                {planner.species_recommendations.species.map((sp, i) => (
                  <div key={i} className="ms-species-card">
                    <div className="ms-species-head">
                      <div>
                        <span className="ms-species-name">{sp.common_name}</span>{' '}
                        <span className="ms-species-sci">({sp.scientific_name})</span>
                      </div>
                      <span className="ms-maint-tag">Maint: {sp.maintenance_level}</span>
                    </div>
                    <div className="ms-species-detail">
                      <strong>Why suitable:</strong> {sp.why_suitable}
                    </div>
                    <div className="ms-species-detail">
                      <strong>Mature canopy:</strong> {sp.mature_size}
                    </div>
                    <div className="ms-species-detail">
                      <strong>Roots:</strong> {sp.root_considerations}
                    </div>
                    <div className="ms-species-detail">
                      <strong>Water:</strong> {sp.water_needs}
                    </div>
                  </div>
                ))}

                <div className="ms-disclaimer-box">
                  <strong>Verification &amp; Data Limitations:</strong>{' '}
                  {planner.species_recommendations.verification_note} Satellite acquisition dates are unavailable in the database; legal land availability and planting permissions require on-site verification.
                </div>
              </section>
            </>
          )}
        </aside>
      </div>
    </div>
  );
}
