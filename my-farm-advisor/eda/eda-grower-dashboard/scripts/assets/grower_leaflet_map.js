(() => {
  const mapId = "field-map";
  let map = null;
  let observer = null;
  let fieldLayers = new Map();
  let labelLayers = new Map();
  let soilLayer = null;
  let ndviLayers = [];

  const boundaryStyle = (selected) => selected
    ? { color: "#ffe45e", weight: 5, opacity: 1, fillColor: "#ffe45e", fillOpacity: 0.22 }
    : { color: "#ffffff", weight: 3, opacity: 1, fillColor: "#f8fafc", fillOpacity: 0.06 };

  function initialize(element, state) {
    map = L.map(element, { zoomControl: true, preferCanvas: false });
    map.createPane("ndviPane");
    map.getPane("ndviPane").style.zIndex = 330;
    map.createPane("soilPane");
    map.getPane("soilPane").style.zIndex = 350;
    map.createPane("fieldPane");
    map.getPane("fieldPane").style.zIndex = 410;
    L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      {
        maxZoom: 19,
        attribution: "Imagery © Esri, Maxar, Earthstar Geographics, and the GIS User Community",
      },
    ).addTo(map);
    map.addControl(L.control.scale({ imperial: true, metric: true, position: "bottomleft" }));
    applyState(element, state, true);
    map.whenReady(() => map.invalidateSize(false));
  }

  function applyState(element, state, initial = false) {
    if (!map || !state) return;
    const visible = new Set(state.visible_fields || []);
    const currentFeatures = new Map((state.fields || []).map((feature) => [
      feature.properties.field_id,
      feature,
    ]));

    for (const [id, layer] of fieldLayers) {
      if (!visible.has(id) || !currentFeatures.has(id)) {
        map.removeLayer(layer);
        fieldLayers.delete(id);
      }
    }
    for (const [id, marker] of labelLayers) {
      if (!visible.has(id)) {
        map.removeLayer(marker);
        labelLayers.delete(id);
      }
    }
    for (const id of visible) {
      const feature = currentFeatures.get(id);
      if (!feature) continue;
      let layer = fieldLayers.get(id);
      if (!layer) {
        layer = L.geoJSON(feature, {
          pane: "fieldPane",
          style: () => boundaryStyle(id === state.selected_field),
          smoothFactor: 0,
        }).addTo(map);
        layer.on("click", () => {
          if (window.dash_clientside?.set_props) {
            window.dash_clientside.set_props("selected-field", { data: id });
          }
        });
        fieldLayers.set(id, layer);
      } else {
        layer.setStyle(boundaryStyle(id === state.selected_field));
      }
      if (!labelLayers.has(id) && state.labels?.[id]) {
        const [lat, lon, label] = state.labels[id];
        const marker = L.marker([lat, lon], {
          pane: "fieldPane",
          interactive: false,
          icon: L.divIcon({
            html: `<span>${String(label)}</span>`,
            className: "field-label-marker",
            iconSize: [70, 24],
            iconAnchor: [35, 12],
          }),
        }).addTo(map);
        labelLayers.set(id, marker);
      }
    }

    if (soilLayer) map.removeLayer(soilLayer);
    soilLayer = null;
    if (state.soils?.length) {
      soilLayer = L.geoJSON(
        { type: "FeatureCollection", features: state.soils },
        {
          pane: "soilPane",
          interactive: false,
          style: (feature) => ({
            color: "#17251d",
            weight: 0.7,
            fillColor: soilColor(feature?.properties?.mukey || "unknown"),
            fillOpacity: 0.58,
          }),
        },
      ).addTo(map);
    }

    for (const layer of ndviLayers) map.removeLayer(layer);
    ndviLayers = (state.ndvi || []).map((overlay) => L.imageOverlay(
      overlay.url,
      overlay.bounds,
      {
        pane: "ndviPane",
        opacity: 0.82,
        interactive: false,
        attribution: `${overlay.sensor} NDVI`,
      },
    ).addTo(map));

    if ((initial || state.fit_bounds) && state.bounds) {
      map.fitBounds(state.bounds, { padding: [24, 24], animate: false });
    }
  }

  function soilColor(key) {
    let hash = 0;
    for (const char of String(key)) hash = (hash * 31 + char.charCodeAt(0)) | 0;
    return `hsl(${Math.abs(hash) % 360} 58% 58%)`;
  }

  function mountIfReady() {
    const element = document.getElementById(mapId);
    if (!element || !window.L) return;
    const serialized = element.getAttribute("data-map-state");
    if (!serialized) return;
    let state;
    try {
      state = JSON.parse(serialized);
    } catch {
      return;
    }
    if (!map) initialize(element, state);
    else if (serialized !== element.dataset.appliedMapState) applyState(element, state);
    element.dataset.appliedMapState = serialized;
  }

  function start() {
    mountIfReady();
    if (!observer) {
      observer = new MutationObserver(mountIfReady);
      observer.observe(document.documentElement, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["data-map-state"],
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start, { once: true });
  } else {
    start();
  }
})();
