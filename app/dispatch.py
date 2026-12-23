from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

EARTH_RADIUS_KM = 6371.0
SECTOR_BOUNDS = (17.390, 17.490, 78.330, 78.450)  # (min_lat, max_lat, min_lon, max_lon)

SAMPLE_INCIDENTS = (
    ("P1 Critical", "Cardiac arrest · CPR in progress", "MG Road & Sector 4 Junction", 17.448, 78.384),
    ("P1 Critical", "Multi-vehicle trauma · airway compromise", "Outer Ring Exit 11", 17.421, 78.356),
    ("P2 Urgent", "Acute dyspnea · SpO2 87% on room air", "Lakeview Medical Plaza", 17.463, 78.414),
    ("P2 Urgent", "Suspected stroke · acute aphasia", "Central Transit Concourse", 17.434, 78.402),
    ("P3 Routine", "Isolated extremity fracture · stable", "Northside Tech Park Gate 2", 17.472, 78.368),
    ("P1 Critical", "Anaphylaxis · stridor after sting", "Botanical Gardens East", 17.456, 78.352),
)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in kilometers between two WGS-84 coordinates."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    arc = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(arc)))


def bearing_degrees(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return compass bearing in degrees from point 1 to point 2."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def eta_minutes(distance_km: float, speed_kmh: float = 48.0) -> int:
    """Estimate travel time in whole minutes for a given distance and speed."""
    if distance_km <= 0.05:
        return 0
    return max(1, round(distance_km / max(15.0, speed_kmh) * 60))


@dataclass
class Hospital:
    hospital_id: str
    name: str
    capability: str
    lat: float
    lon: float
    ed_beds_free: int
    icu_beds_free: int
    status: str = "Open"


@dataclass
class Ambulance:
    unit_id: str
    tier: str
    crew: str
    lat: float
    lon: float
    home_lat: float
    home_lon: float
    status: str = "Available"
    speed_kmh: float = 28.0
    heading_deg: float = 0.0
    assigned_call_id: str | None = None
    target_hospital_id: str | None = None
    scene_ticks: int = 0
    patrol_phase: float = 0.0


@dataclass
class EmergencyCall:
    call_id: str
    priority: str
    complaint: str
    location: str
    lat: float
    lon: float
    received_at: str
    status: str = "Queued"
    assigned_unit_id: str | None = None
    hospital_id: str | None = None
    cleared_ticks: int = 0


@dataclass
class DispatchCenter:
    """Simulated offline 911 CAD state for ambulances, live calls, and nearby hospitals."""

    calls: list[EmergencyCall] = field(default_factory=list)
    ambulances: list[Ambulance] = field(default_factory=list)
    hospitals: list[Hospital] = field(default_factory=list)
    running: bool = True
    tick_count: int = 0
    _next_call_num: int = 412
    _sample_index: int = 0

    @classmethod
    def demo(cls) -> DispatchCenter:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        hospitals = [
            Hospital("HOSP-01", "Metro General Trauma", "Level I Trauma · PCI", 17.444, 78.396, 6, 3, "Open"),
            Hospital("HOSP-02", "St. Jude Cardiac & Stroke", "Cardiac · Stroke", 17.428, 78.418, 4, 2, "Open"),
            Hospital("HOSP-03", "Westside Medical Center", "Level II Trauma", 17.458, 78.355, 2, 1, "Busy"),
            Hospital("HOSP-04", "Northgate Community ED", "Acute Care ED", 17.476, 78.392, 0, 0, "Divert"),
            Hospital("HOSP-05", "Harborview Regional", "Level II · Pediatrics", 17.412, 78.374, 5, 2, "Open"),
        ]
        ambulances = [
            Ambulance("ALS-101", "ALS", "Paramedic / EMT-P", 17.452, 78.388, 17.452, 78.388,
                      status="En Route", speed_kmh=58.0, assigned_call_id="CALL-409", target_hospital_id="HOSP-01"),
            Ambulance("ALS-104", "ALS", "Paramedic / RN", 17.431, 78.366, 17.431, 78.366,
                      status="Available", speed_kmh=24.0, patrol_phase=0.5),
            Ambulance("BLS-202", "BLS", "2x EMT-B", 17.466, 78.411, 17.466, 78.411,
                      status="Available", speed_kmh=22.0, patrol_phase=1.8),
            Ambulance("CCT-305", "CCT", "Flight Nurse / Medic", 17.419, 78.404, 17.419, 78.404,
                      status="Transporting", speed_kmh=54.0, assigned_call_id="CALL-408", target_hospital_id="HOSP-02"),
            Ambulance("ALS-118", "ALS", "Paramedic / EMT-A", 17.441, 78.347, 17.441, 78.347,
                      status="Available", speed_kmh=26.0, patrol_phase=3.1),
        ]
        calls = [
            EmergencyCall("CALL-408", "P1 Critical", "STEMI · crushing chest pain", "South Ring Interchange",
                          17.416, 78.395, now, status="Transporting", assigned_unit_id="CCT-305", hospital_id="HOSP-02"),
            EmergencyCall("CALL-409", "P1 Critical", "Severe dyspnea · suspected PE", "Midtown Market Square",
                          17.446, 78.378, now, status="Dispatched", assigned_unit_id="ALS-101", hospital_id="HOSP-01"),
            EmergencyCall("CALL-410", "P2 Urgent", "MVA two-vehicle · neck pain", "West Arterial Mile 4",
                          17.439, 78.352, now, status="Queued"),
            EmergencyCall("CALL-411", "P3 Routine", "Fall at residence · hip pain", "North Park Avenue 19",
                          17.469, 78.401, now, status="Queued"),
        ]
        return cls(calls=calls, ambulances=ambulances, hospitals=hospitals)

    def find_call(self, call_id: str | None) -> EmergencyCall | None:
        return next((item for item in self.calls if item.call_id == call_id), None)

    def find_unit(self, unit_id: str | None) -> Ambulance | None:
        return next((item for item in self.ambulances if item.unit_id == unit_id), None)

    def find_hospital(self, hospital_id: str | None) -> Hospital | None:
        return next((item for item in self.hospitals if item.hospital_id == hospital_id), None)

    def nearby_hospitals(self, lat: float, lon: float) -> list[tuple[Hospital, float, int]]:
        """Return hospitals sorted by distance from (lat, lon), preferring non-divert on ties."""
        ranked = []
        for hospital in self.hospitals:
            dist = haversine_km(lat, lon, hospital.lat, hospital.lon)
            ranked.append((hospital, dist, eta_minutes(dist, 52.0)))
        ranked.sort(key=lambda row: (row[0].status == "Divert", row[1]))
        return ranked

    def best_available_unit(self, call: EmergencyCall) -> Ambulance | None:
        available = [unit for unit in self.ambulances if unit.status == "Available"]
        if not available:
            return None
        return min(
            available,
            key=lambda unit: (
                0 if (call.priority == "P1 Critical" and unit.tier in {"ALS", "CCT"}) else 1,
                haversine_km(unit.lat, unit.lon, call.lat, call.lon),
            ),
        )

    def add_incoming_call(self) -> EmergencyCall:
        """Create and enqueue a new simulated 911 emergency call."""
        priority, complaint, location, base_lat, base_lon = SAMPLE_INCIDENTS[
            self._sample_index % len(SAMPLE_INCIDENTS)
        ]
        offset = ((self._sample_index % 5) - 2) * 0.0025
        self._sample_index += 1
        call = EmergencyCall(
            call_id=f"CALL-{self._next_call_num}",
            priority=priority,
            complaint=complaint,
            location=location,
            lat=round(base_lat + offset, 5),
            lon=round(base_lon - offset, 5),
            received_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            status="Queued",
        )
        self._next_call_num += 1
        self.calls.insert(0, call)
        return call

    def dispatch_nearest(self, call_id: str) -> tuple[Ambulance, Hospital] | None:
        """Assign the closest suitable available ambulance and nearest open hospital to a call."""
        call = self.find_call(call_id)
        if not call or call.status == "Cleared":
            return None
        unit = self.find_unit(call.assigned_unit_id) if call.assigned_unit_id else self.best_available_unit(call)
        if not unit:
            return None
        hospital = self.find_hospital(call.hospital_id) if call.hospital_id else self.nearby_hospitals(call.lat, call.lon)[0][0]
        unit.status = "En Route"
        unit.speed_kmh = 58.0 if call.priority == "P1 Critical" else 48.0
        unit.assigned_call_id = call.call_id
        unit.target_hospital_id = hospital.hospital_id
        unit.scene_ticks = 0
        call.assigned_unit_id = unit.unit_id
        call.hospital_id = hospital.hospital_id
        call.status = "Dispatched"
        return unit, hospital

    def assign_hospital(self, call_id: str, hospital_id: str) -> bool:
        call = self.find_call(call_id)
        hospital = self.find_hospital(hospital_id)
        if not call or not hospital or hospital.status == "Divert":
            return False
        call.hospital_id = hospital.hospital_id
        if unit := self.find_unit(call.assigned_unit_id):
            unit.target_hospital_id = hospital.hospital_id
        return True

    def clear_call(self, call_id: str) -> bool:
        call = self.find_call(call_id)
        if not call:
            return False
        call.status = "Cleared"
        if unit := self.find_unit(call.assigned_unit_id):
            unit.status = "Available"
            unit.speed_kmh = 24.0
            unit.assigned_call_id = None
            unit.target_hospital_id = None
            unit.scene_ticks = 0
        return True

    def unit_eta_minutes(self, unit: Ambulance) -> int | None:
        if unit.status == "En Route" and (call := self.find_call(unit.assigned_call_id)):
            return eta_minutes(haversine_km(unit.lat, unit.lon, call.lat, call.lon), unit.speed_kmh)
        if unit.status == "Transporting" and (hospital := self.find_hospital(unit.target_hospital_id)):
            return eta_minutes(haversine_km(unit.lat, unit.lon, hospital.lat, hospital.lon), unit.speed_kmh)
        return None

    def step(self, dt_seconds: float = 1.0) -> None:
        """Advance live ambulance positions, call lifecycle, and periodic simulated calls."""
        if not self.running:
            return
        self.tick_count += 1
        for unit in self.ambulances:
            self._advance_unit(unit, dt_seconds)
        if self.tick_count % 25 == 0 and sum(c.status != "Cleared" for c in self.calls) < 6:
            self.add_incoming_call()
        for call in self.calls:
            if call.status == "Cleared":
                call.cleared_ticks += 1
        if len(self.calls) > 8:
            self.calls = [c for c in self.calls if c.status != "Cleared" or c.cleared_ticks < 8][:8]

    def _advance_unit(self, unit: Ambulance, dt_seconds: float) -> None:
        if unit.status == "Available":
            unit.patrol_phase += 0.14 * dt_seconds
            target_lat = unit.home_lat + 0.0045 * math.sin(unit.patrol_phase)
            target_lon = unit.home_lon + 0.0055 * math.cos(unit.patrol_phase * 0.7)
            unit.heading_deg = bearing_degrees(unit.lat, unit.lon, target_lat, target_lon)
            unit.lat, unit.lon = target_lat, target_lon
            unit.speed_kmh = 24.0
            return
        call = self.find_call(unit.assigned_call_id)
        if not call:
            unit.status = "Available"
            return
        if unit.status == "En Route":
            arrived = self._move_toward(unit, call.lat, call.lon, dt_seconds)
            if arrived:
                unit.status = "On Scene"
                unit.speed_kmh = 0.0
                unit.scene_ticks = 0
                call.status = "On Scene"
        elif unit.status == "On Scene":
            unit.scene_ticks += 1
            if unit.scene_ticks >= 6:
                hospital = self.find_hospital(unit.target_hospital_id) or self.nearby_hospitals(call.lat, call.lon)[0][0]
                unit.target_hospital_id = hospital.hospital_id
                call.hospital_id = hospital.hospital_id
                unit.status = "Transporting"
                unit.speed_kmh = 54.0
                call.status = "Transporting"
        elif unit.status == "Transporting":
            hospital = self.find_hospital(unit.target_hospital_id)
            if not hospital:
                self.clear_call(call.call_id)
                return
            if self._move_toward(unit, hospital.lat, hospital.lon, dt_seconds):
                self.clear_call(call.call_id)

    @staticmethod
    def _move_toward(unit: Ambulance, target_lat: float, target_lon: float, dt_seconds: float) -> bool:
        dist_km = haversine_km(unit.lat, unit.lon, target_lat, target_lon)
        # Accelerated demo scale (6x real speed) so live unit movement is clearly visible in UI.
        step_km = (max(20.0, unit.speed_kmh) / 3600.0) * dt_seconds * 6.0
        unit.heading_deg = bearing_degrees(unit.lat, unit.lon, target_lat, target_lon)
        if dist_km <= step_km or dist_km < 0.05:
            unit.lat, unit.lon = target_lat, target_lon
            return True
        fraction = step_km / dist_km
        unit.lat += (target_lat - unit.lat) * fraction
        unit.lon += (target_lon - unit.lon) * fraction
        return False
