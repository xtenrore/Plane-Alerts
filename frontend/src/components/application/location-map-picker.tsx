import React, { useEffect, useRef } from "react";
import L from "leaflet";

export interface LocationMapPickerProps {
  /** Currently selected target pin (null when waiting for user to click a specific location). */
  selected: { lat: number; lon: number } | null;
  /** Optional live GPS reference dot (shown unselected when picking a different location). */
  referenceLocation?: { lat: number; lon: number } | null;
  /** Alert radius in km drawn around the selected pin. */
  radiusKm?: number;
  /** Called whenever the user clicks on the map to choose or move their spotting location. */
  onSelect: (coords: { lat: number; lon: number }) => void;
  heightClass?: string;
}

export function LocationMapPicker({
  selected,
  referenceLocation,
  radiusKm = 15,
  onSelect,
  heightClass = "h-72 sm:h-80",
}: LocationMapPickerProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<L.Map | null>(null);
  const selectedMarkerRef = useRef<L.CircleMarker | null>(null);
  const radiusCircleRef = useRef<L.Circle | null>(null);
  const refMarkerRef = useRef<L.CircleMarker | null>(null);
  const onSelectRef = useRef(onSelect);
  onSelectRef.current = onSelect;

  useEffect(() => {
    const el = containerRef.current;
    if (!el || mapRef.current) return;

    const initialCenter: [number, number] = selected
      ? [selected.lat, selected.lon]
      : referenceLocation
        ? [referenceLocation.lat, referenceLocation.lon]
        : [20, 0];
    const initialZoom = selected || referenceLocation ? 10 : 2;

    const map = L.map(el, {
      center: initialCenter,
      zoom: initialZoom,
      zoomControl: true,
      attributionControl: true,
    });

    L.tileLayer("https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png", {
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OSM</a> &copy; <a href="https://carto.com/">CARTO</a>',
      subdomains: "abcd",
      maxZoom: 19,
    }).addTo(map);

    map.on("click", (evt: L.LeafletMouseEvent) => {
      onSelectRef.current({
        lat: Number(evt.latlng.lat.toFixed(5)),
        lon: Number(evt.latlng.lng.toFixed(5)),
      });
    });

    mapRef.current = map;
    const timer = window.setTimeout(() => map.invalidateSize(), 150);

    return () => {
      window.clearTimeout(timer);
      map.remove();
      mapRef.current = null;
      selectedMarkerRef.current = null;
      radiusCircleRef.current = null;
      refMarkerRef.current = null;
    };
  }, []);

  // Sync unselected reference GPS marker
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;

    if (refMarkerRef.current) {
      refMarkerRef.current.remove();
      refMarkerRef.current = null;
    }

    if (referenceLocation) {
      refMarkerRef.current = L.circleMarker([referenceLocation.lat, referenceLocation.lon], {
        radius: 7,
        color: "#38bdf8",
        weight: 2,
        dashArray: "3 3",
        fillColor: "#38bdf8",
        fillOpacity: 0.25,
      })
        .bindTooltip("Your current GPS (reference)", { direction: "top" })
        .addTo(map);
    }
  }, [referenceLocation]);

  // Sync selected spotting pin + alert radius circle
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;

    if (selectedMarkerRef.current) {
      selectedMarkerRef.current.remove();
      selectedMarkerRef.current = null;
    }
    if (radiusCircleRef.current) {
      radiusCircleRef.current.remove();
      radiusCircleRef.current = null;
    }

    if (selected) {
      selectedMarkerRef.current = L.circleMarker([selected.lat, selected.lon], {
        radius: 8,
        color: "#f4f4f8",
        weight: 2.5,
        fillColor: "#7c6cff",
        fillOpacity: 0.95,
      })
        .bindTooltip(`Selected (${selected.lat.toFixed(4)}, ${selected.lon.toFixed(4)})`, { direction: "top" })
        .addTo(map);

      radiusCircleRef.current = L.circle([selected.lat, selected.lon], {
        radius: Math.max(1, radiusKm) * 1000,
        color: "#7c6cff",
        weight: 1.5,
        fillColor: "#7c6cff",
        fillOpacity: 0.1,
      }).addTo(map);

      map.setView([selected.lat, selected.lon], Math.max(map.getZoom(), 10), { animate: true });
    } else if (referenceLocation) {
      map.setView([referenceLocation.lat, referenceLocation.lon], Math.max(map.getZoom(), 9), { animate: true });
    }
  }, [selected, radiusKm, referenceLocation]);

  return (
    <div className="overflow-hidden rounded-xl border border-[#272c3d] bg-[#09090b]">
      <div ref={containerRef} className={`w-full ${heightClass}`} data-pa-leaflet-map="true" />
    </div>
  );
}
