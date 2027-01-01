from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.triage_protocols import evaluate_triage

EARTH_RADIUS_KM = 6371.0
DEFAULT_CENTER = (17.4425, 78.3845)  # Hyderabad HITEC / Madhapur sector
UNIT_IDS = ("ALS-101", "ALS-104", "BLS-202", "CCT-305", "ALS-118")

SAMPLE_INCIDENTS = (
    ("P1 Critical", "Cardiac arrest · CPR in progress", "Cyber Towers Junction", 17.4504, 78.3812),
    ("P1 Critical", "Multi-vehicle trauma · airway compromise", "Durgam Cheruvu Cable Bridge", 17.4296, 78.3886),
    ("P2 Urgent", "Acute dyspnea · SpO2 87% on room air", "Kondapur Cross Road", 17.4622, 78.3665),
    ("P2 Urgent", "Suspected stroke · acute aphasia", "Jubilee Hills Checkpost", 17.4288, 78.4126),
    ("P3 Routine", "Isolated extremity fracture · stable", "Mindspace Underpass", 17.4418, 78.3772),
    ("P1 Critical", "Anaphylaxis · stridor after sting", "Gachibowli Flyover", 17.4401, 78.3489),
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


def cardinal_direction(deg: float) -> str:
    """Return an 8-point compass direction (N, NE, E, ...) for a bearing in degrees."""
    dirs = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
    return dirs[int(((deg % 360.0) + 22.5) // 45.0) % 8]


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
    source: str = "Built-in sector"
    exchange_facility: str = "demo-fhir"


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
    route_points: list[tuple[float, float]] = field(default_factory=list)
    hospital_route_points: list[tuple[float, float]] = field(default_factory=list)
    route_distance_km: float | None = None
    route_eta_min: int | None = None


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
    caller_phone: str = ""
    location_source: str = "CAD Dispatch"
    triage_notes: str = ""
    acknowledged: bool = False
    triage_protocol: str = ""
    determinant_code: str = ""
    pai_instructions: list[str] = field(default_factory=list)
    backup_unit_ids: list[str] = field(default_factory=list)
    escalation_level: str = "Standard"
    ed_activation: str = ""
    ed_bay: str = ""
    uncertainty_m: float | None = None
    patient_contact_at: str | None = None
    milestones: list[dict] = field(default_factory=list)
    notes: list[dict] = field(default_factory=list)

    def add_milestone(self, state: str, actor: str, detail: str = "") -> None:
        self.milestones.append({
            "state": state,
            "actor": actor,
            "detail": detail,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })

    def add_note(self, author: str, text: str) -> None:
        cleaned = str(text or "").strip()[:280]
        if cleaned:
            self.notes.append({
                "author": str(author)[:48],
                "text": cleaned,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })


@dataclass
class DispatchCenter:
    """Offline-capable 112 CAD state for ambulances, live calls, and nearby hospitals."""

    calls: list[EmergencyCall] = field(default_factory=list)
    ambulances: list[Ambulance] = field(default_factory=list)
    hospitals: list[Hospital] = field(default_factory=list)
    running: bool = True
    auto_simulate: bool = True
    production_mode: bool = False
    tick_count: int = 0
    center_lat: float = DEFAULT_CENTER[0]
    center_lon: float = DEFAULT_CENTER[1]
    _next_call_num: int = 412
    _sample_index: int = 0

    @classmethod
    def production(cls) -> DispatchCenter:
        """Create a clean production CAD workspace without synthetic incidents or auto-advance."""
        center = cls.demo()
        center.calls = []
        center.auto_simulate = False
        center.production_mode = True
        for unit in center.ambulances:
            unit.status = "Available"
            unit.speed_kmh = 0.0
            unit.assigned_call_id = None
            unit.target_hospital_id = None
            unit.route_points = []
            unit.hospital_route_points = []
        return center

    @classmethod
    def from_config(cls, config: dict, *, production: bool = True) -> DispatchCenter:
        """Instantiate CAD workspace from a JSON deployment configuration file."""
        sector = config.get("sector") or {}
        center_lat = float(sector.get("lat", DEFAULT_CENTER[0]))
        center_lon = float(sector.get("lon", DEFAULT_CENTER[1]))
        hospitals = [
            Hospital(
                hospital_id=str(row["hospital_id"]),
                name=str(row["name"]),
                capability=str(row.get("capability") or "Hospital ED"),
                lat=float(row["lat"]),
                lon=float(row["lon"]),
                ed_beds_free=int(row.get("ed_beds_free", 4)),
                icu_beds_free=int(row.get("icu_beds_free", 2)),
                status=str(row.get("status") or "Open"),
                source=str(row.get("source") or "Configured Fleet"),
                exchange_facility=str(row.get("exchange_facility") or "demo-fhir"),
            )
            for row in config.get("hospitals", [])
        ]
        ambulances = [
            Ambulance(
                unit_id=str(row["unit_id"]),
                tier=str(row.get("tier") or "ALS"),
                crew=str(row.get("crew") or "Paramedic Crew"),
                lat=float(row.get("lat", center_lat)),
                lon=float(row.get("lon", center_lon)),
                home_lat=float(row.get("home_lat", row.get("lat", center_lat))),
                home_lon=float(row.get("home_lon", row.get("lon", center_lon))),
                status="Available",
                speed_kmh=0.0 if production else 24.0,
            )
            for row in config.get("ambulances", [])
        ]
        base = cls.production() if production else cls.demo()
        return cls(
            calls=[] if production else base.calls,
            ambulances=ambulances or base.ambulances,
            hospitals=hospitals or base.hospitals,
            running=True,
            auto_simulate=not production,
            production_mode=production,
            center_lat=center_lat,
            center_lon=center_lon,
        )

    @classmethod
    def demo(cls) -> DispatchCenter:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        hospitals = [
            Hospital("HOSP-01", "Medicover Hospitals Madhapur", "Level I Trauma · PCI", 17.4486, 78.3806, 6, 3, "Open",
                     exchange_facility="demo-fhir"),
            Hospital("HOSP-02", "Apollo Hospitals Jubilee Hills", "Tertiary · Cardiac/Stroke", 17.4159, 78.4136, 4, 2, "Open",
                     exchange_facility="demo-fhir"),
            Hospital("HOSP-03", "KIMS Hospitals Kondapur", "Level II Trauma · ED", 17.4658, 78.3679, 2, 1, "Busy",
                     exchange_facility="demo-pdf"),
            Hospital("HOSP-04", "CARE Hospitals HITEC City", "Acute Care · PCI", 17.4347, 78.3741, 5, 2, "Open",
                     exchange_facility="demo-fhir"),
            Hospital("HOSP-05", "Yashoda Hospitals HITEC", "Multi-Specialty ED", 17.4547, 78.3728, 0, 0, "Divert",
                     exchange_facility="demo-pdf"),
        ]
        ambulances = [
            Ambulance("ALS-101", "ALS", "Paramedic / EMT-P", 17.4552, 78.3910, 17.4552, 78.3910,
                      status="En Route", speed_kmh=58.0, assigned_call_id="CALL-409", target_hospital_id="HOSP-04"),
            Ambulance("ALS-104", "ALS", "Paramedic / RN", 17.4320, 78.3620, 17.4320, 78.3620,
                      status="Available", speed_kmh=24.0, patrol_phase=0.5),
            Ambulance("BLS-202", "BLS", "2x EMT-B", 17.4640, 78.3980, 17.4640, 78.3980,
                      status="Available", speed_kmh=22.0, patrol_phase=1.8),
            Ambulance("CCT-305", "CCT", "Flight Nurse / Medic", 17.4235, 78.3985, 17.4235, 78.3985,
                      status="Transporting", speed_kmh=54.0, assigned_call_id="CALL-408", target_hospital_id="HOSP-02"),
            Ambulance("ALS-118", "ALS", "Paramedic / EMT-A", 17.4410, 78.3520, 17.4410, 78.3520,
                      status="Available", speed_kmh=26.0, patrol_phase=3.1),
        ]
        calls = [
            EmergencyCall("CALL-408", "P1 Critical", "STEMI · crushing chest pain", "Durgam Cheruvu Road",
                          17.4272, 78.3895, now, status="Transporting", assigned_unit_id="CCT-305", hospital_id="HOSP-02"),
            EmergencyCall("CALL-409", "P1 Critical", "Severe dyspnea · suspected PE", "HITEC Mindspace Circle",
                          17.4412, 78.3788, now, status="Dispatched", assigned_unit_id="ALS-101", hospital_id="HOSP-04"),
            EmergencyCall("CALL-410", "P2 Urgent", "MVA two-vehicle · neck pain", "Gachibowli Outer Ring",
                          17.4395, 78.3555, now, status="Queued"),
            EmergencyCall("CALL-411", "P3 Routine", "Fall at residence · hip pain", "Jubilee Enclave Road 4",
                          17.4565, 78.3885, now, status="Queued"),
        ]
        return cls(calls=calls, ambulances=ambulances, hospitals=hospitals)

    def find_call(self, call_id: str | None) -> EmergencyCall | None:
        return next((item for item in self.calls if item.call_id == call_id), None)

    def find_unit(self, unit_id: str | None) -> Ambulance | None:
        return next((item for item in self.ambulances if item.unit_id == unit_id), None)

    def find_hospital(self, hospital_id: str | None) -> Hospital | None:
        return next((item for item in self.hospitals if item.hospital_id == hospital_id), None)

    def handover_target(self, call_id: str | None = None, hospital_id: str | None = None) -> tuple[Hospital | None, str]:
        """Resolve the destination hospital and relay facility profile for a dispatch call."""
        call = self.find_call(call_id)
        hospital = None
        if call and call.hospital_id:
            hospital = self.find_hospital(call.hospital_id)
        if hospital is None and hospital_id:
            hospital = self.find_hospital(hospital_id)
        if hospital is None and call:
            hospital = self.nearby_hospitals(call.lat, call.lon)[0][0]
        if hospital is None and self.hospitals:
            hospital = next((item for item in self.hospitals if item.status != "Divert"), self.hospitals[0])
        facility = hospital.exchange_facility if hospital else "demo-fhir"
        return hospital, facility

    def nearby_hospitals(self, lat: float, lon: float) -> list[tuple[Hospital, float, int]]:
        """Return hospitals sorted by distance from (lat, lon), preferring non-divert on ties."""
        ranked = []
        for hospital in self.hospitals:
            dist = haversine_km(lat, lon, hospital.lat, hospital.lon)
            ranked.append((hospital, dist, eta_minutes(dist, 42.0)))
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

    def create_call(
        self,
        *,
        priority: str,
        complaint: str,
        location: str,
        lat: float | None = None,
        lon: float | None = None,
        caller_phone: str = "",
        triage_notes: str = "",
        location_source: str = "112 Intake",
        triage_protocol: str = "",
        conscious: bool = True,
        breathing: bool = True,
        severe_bleeding: bool = False,
        uncertainty_m: float | None = None,
    ) -> EmergencyCall:
        """Create a real 112 incident with protocol triage, PAI, ANI/ALI, and milestone log."""
        valid_priority = priority if priority in {"P1 Critical", "P2 Urgent", "P3 Routine"} else "P2 Urgent"
        det_code = ""
        pai: list[str] = []
        activation = ""
        if triage_protocol:
            triaged = evaluate_triage(
                triage_protocol, conscious=conscious, breathing=breathing, severe_bleeding=severe_bleeding,
            )
            det_code = triaged["determinant_code"]
            pai = list(triaged["pai_instructions"])
            activation = str(triaged["activation_hint"] or "")
            # Never downgrade caller-selected P1; escalate if protocol requires P1 Critical
            if triaged["priority"] == "P1 Critical":
                valid_priority = "P1 Critical"
            elif priority not in {"P1 Critical", "P2 Urgent", "P3 Routine"}:
                valid_priority = triaged["priority"]
        call = EmergencyCall(
            call_id=f"CALL-{self._next_call_num}",
            priority=valid_priority,
            complaint=str(complaint or "Emergency medical dispatch").strip()[:140],
            location=str(location or "Sector pin").strip()[:140],
            lat=round(float(lat if lat is not None else self.center_lat), 5),
            lon=round(float(lon if lon is not None else self.center_lon), 5),
            received_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            status="Queued",
            caller_phone=str(caller_phone or "").strip()[:32],
            location_source=str(location_source or "112 Intake")[:40],
            triage_notes=str(triage_notes or "").strip()[:280],
            triage_protocol=triage_protocol,
            determinant_code=det_code,
            pai_instructions=pai,
            ed_activation=activation,
            uncertainty_m=round(float(uncertainty_m), 1) if uncertainty_m is not None else None,
        )
        detail = f"Intake via {call.location_source}" + (f" [{det_code}]" if det_code else "")
        call.add_milestone("Queued", "operator", detail)
        if call.triage_notes:
            call.add_note("Triage", call.triage_notes)
        self._next_call_num += 1
        self.calls.insert(0, call)
        return call

    def add_incoming_call(self) -> EmergencyCall:
        """Create and enqueue a new simulated 112 emergency call near the current sector center."""
        priority, complaint, location, base_lat, base_lon = SAMPLE_INCIDENTS[
            self._sample_index % len(SAMPLE_INCIDENTS)
        ]
        dlat = base_lat - DEFAULT_CENTER[0]
        dlon = base_lon - DEFAULT_CENTER[1]
        offset = ((self._sample_index % 5) - 2) * 0.0022
        self._sample_index += 1
        return self.create_call(
            priority=priority,
            complaint=complaint,
            location=location if (abs(self.center_lat - DEFAULT_CENTER[0]) < 0.1) else "Local Sector Incident",
            lat=self.center_lat + dlat + offset,
            lon=self.center_lon + dlon - offset,
            location_source="AML / Cell Sector",
        )

    def set_hospitals_from_osm(self, rows: list[dict]) -> int:
        """Replace sector hospitals with live OpenStreetMap Overpass results."""
        if not rows:
            return 0
        updated = []
        for index, row in enumerate(rows):
            ed = 3 + ((index * 2) % 6)
            icu = 1 + (index % 3)
            status = "Busy" if index == len(rows) - 1 and len(rows) > 3 else "Open"
            updated.append(Hospital(
                hospital_id=f"OSM-{index + 1:02d}",
                name=row["name"],
                capability=row.get("capability", "Hospital ED"),
                lat=float(row["lat"]),
                lon=float(row["lon"]),
                ed_beds_free=ed,
                icu_beds_free=icu,
                status=status,
                source="OpenStreetMap",
                exchange_facility="demo-pdf" if index % 3 == 2 else "demo-fhir",
            ))
        self.hospitals = updated
        for call in self.calls:
            if call.status != "Cleared":
                nearest = self.nearby_hospitals(call.lat, call.lon)[0][0]
                call.hospital_id = nearest.hospital_id
                if unit := self.find_unit(call.assigned_unit_id):
                    unit.target_hospital_id = nearest.hospital_id
                    unit.hospital_route_points = []
        return len(updated)

    def recenter_sector(self, lat: float, lon: float) -> None:
        """Relocate the dispatch sector center, calls, and fleet around a searched city."""
        dlat = lat - self.center_lat
        dlon = lon - self.center_lon
        self.center_lat, self.center_lon = lat, lon
        for unit in self.ambulances:
            unit.lat += dlat
            unit.lon += dlon
            unit.home_lat += dlat
            unit.home_lon += dlon
            unit.route_points = []
            unit.hospital_route_points = []
            unit.route_distance_km = None
            unit.route_eta_min = None
        for call in self.calls:
            call.lat += dlat
            call.lon += dlon
            if abs(dlat) > 0.05 or abs(dlon) > 0.05:
                call.location = f"Sector ({call.lat:.4f}, {call.lon:.4f})"

    def set_unit_route(
        self, unit_id: str, leg: str, points: list[tuple[float, float]], distance_km: float, eta_min: int
    ) -> None:
        unit = self.find_unit(unit_id)
        if not unit:
            return
        if leg == "to_call":
            unit.route_points = list(points)
            unit.route_distance_km = distance_km
            unit.route_eta_min = eta_min
        elif leg == "to_hospital":
            unit.hospital_route_points = list(points)
            if unit.status == "Transporting":
                unit.route_points = list(points)
                unit.route_distance_km = distance_km
                unit.route_eta_min = eta_min

    def dispatch_nearest(
        self, call_id: str, unit_id: str | None = None, *, backup: bool = False
    ) -> tuple[Ambulance, Hospital] | None:
        """Assign an explicit unit, nearest available ambulance, or backup mutual-aid unit."""
        call = self.find_call(call_id)
        if not call or call.status == "Cleared":
            return None
        if backup and call.assigned_unit_id:
            unit = self.find_unit(unit_id) if unit_id else self.best_available_unit(call)
            if not unit or unit.status != "Available" or unit.unit_id == call.assigned_unit_id:
                return None
            hospital = self.find_hospital(call.hospital_id) or self.nearby_hospitals(call.lat, call.lon)[0][0]
            unit.status = "En Route"
            unit.speed_kmh = 58.0
            unit.assigned_call_id = call.call_id
            unit.target_hospital_id = hospital.hospital_id
            unit.route_points = []
            unit.hospital_route_points = []
            if unit.unit_id not in call.backup_unit_ids:
                call.backup_unit_ids.append(unit.unit_id)
            call.add_milestone("Backup Dispatched", unit.unit_id, f"Mutual aid supporting {call.assigned_unit_id}")
            return unit, hospital
        if unit_id:
            requested = self.find_unit(unit_id)
            if not requested or (requested.status != "Available" and requested.assigned_call_id != call.call_id):
                return None
            if call.assigned_unit_id and call.assigned_unit_id != requested.unit_id:
                if prev := self.find_unit(call.assigned_unit_id):
                    prev.status = "Available"
                    prev.speed_kmh = 24.0 if self.auto_simulate else 0.0
                    prev.assigned_call_id = None
                    prev.target_hospital_id = None
                    prev.scene_ticks = 0
                    prev.route_points = []
                    prev.hospital_route_points = []
                    prev.route_distance_km = None
                    prev.route_eta_min = None
            unit = requested
        else:
            unit = self.find_unit(call.assigned_unit_id) if call.assigned_unit_id else self.best_available_unit(call)
        if not unit:
            return None
        hospital = self.find_hospital(call.hospital_id) if call.hospital_id else self.nearby_hospitals(call.lat, call.lon)[0][0]
        unit.status = "En Route"
        unit.speed_kmh = 58.0 if call.priority == "P1 Critical" else 48.0
        unit.assigned_call_id = call.call_id
        unit.target_hospital_id = hospital.hospital_id
        unit.scene_ticks = 0
        unit.route_points = []
        unit.hospital_route_points = []
        unit.route_distance_km = None
        unit.route_eta_min = None
        call.assigned_unit_id = unit.unit_id
        call.hospital_id = hospital.hospital_id
        call.status = "Dispatched"
        call.acknowledged = False
        call.add_milestone("Dispatched", unit.unit_id, f"Assigned to {hospital.name}")
        return unit, hospital

    def ambulance_action(
        self,
        unit_id: str,
        action: str,
        *,
        hospital_id: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
        speed_kmh: float | None = None,
        heading_deg: float | None = None,
    ) -> bool:
        """Execute an in-vehicle ambulance workflow transition or live telemetry update."""
        unit = self.find_unit(unit_id)
        if not unit:
            return False
        if action == "update_location":
            if lat is None or lon is None or not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                return False
            if heading_deg is not None:
                unit.heading_deg = float(heading_deg) % 360.0
            elif abs(lat - unit.lat) > 1e-6 or abs(lon - unit.lon) > 1e-6:
                unit.heading_deg = bearing_degrees(unit.lat, unit.lon, lat, lon)
            unit.lat, unit.lon = float(lat), float(lon)
            if speed_kmh is not None and 0.0 <= speed_kmh <= 180.0:
                unit.speed_kmh = float(speed_kmh)
            unit.route_points = []
            if unit.status == "Transporting":
                unit.hospital_route_points = []
            unit.route_distance_km = None
            unit.route_eta_min = None
            return True
        if action == "toggle_oos":
            if unit.status == "Out of Service":
                unit.status = "Available"
                unit.speed_kmh = 24.0 if self.auto_simulate else 0.0
                return True
            if unit.status == "Available":
                unit.status = "Out of Service"
                unit.speed_kmh = 0.0
                return True
            return False
        call = self.find_call(unit.assigned_call_id)
        if not call:
            return False
        if action == "acknowledge":
            if not call.acknowledged:
                call.acknowledged = True
                call.add_milestone("Crew Acknowledged", unit_id, "MDT dispatch confirmed")
            return True
        if action == "patient_contact":
            if not call.patient_contact_at:
                call.patient_contact_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                call.add_milestone("Patient Contact", unit_id, "At patient side")
            return True
        if action in {"request_backup", "escalate_mci"}:
            level = "MCI Alert" if action == "escalate_mci" else "ALS Backup Requested"
            call.escalation_level = level
            if level == "MCI Alert":
                call.priority = "P1 Critical"
            call.add_milestone(level, unit_id, f"Requested by {unit_id}")
            call.add_note(unit_id, f"URGENT: {level} initiated on scene.")
            return True
        if action == "arrived_scene":
            if unit.status not in {"En Route", "On Scene"}:
                return False
            unit.status = "On Scene"
            unit.speed_kmh = 0.0
            unit.lat, unit.lon = call.lat, call.lon
            unit.scene_ticks = 0
            unit.route_points = []
            unit.route_distance_km = 0.0
            unit.route_eta_min = 0
            call.status = "On Scene"
            call.acknowledged = True
            call.add_milestone("On Scene", unit_id, call.location)
            return True
        if action == "begin_transport":
            if unit.status not in {"En Route", "On Scene", "Transporting"}:
                return False
            hospital = (
                self.find_hospital(hospital_id)
                if hospital_id
                else (self.find_hospital(unit.target_hospital_id) or self.nearby_hospitals(call.lat, call.lon)[0][0])
            )
            if not hospital or hospital.status == "Divert":
                return False
            unit.target_hospital_id = hospital.hospital_id
            call.hospital_id = hospital.hospital_id
            unit.status = "Transporting"
            unit.speed_kmh = 54.0
            unit.route_points = list(unit.hospital_route_points)
            unit.route_distance_km = None
            unit.route_eta_min = None
            call.status = "Transporting"
            call.add_milestone("Transporting", unit_id, hospital.name)
            return True
        if action == "arrived_hospital":
            if unit.status not in {"On Scene", "Transporting", "En Route"}:
                return False
            if hospital := self.find_hospital(unit.target_hospital_id):
                unit.lat, unit.lon = hospital.lat, hospital.lon
                call.add_milestone("At Hospital", unit_id, hospital.name)
            if unit.unit_id in call.backup_unit_ids and unit.unit_id != call.assigned_unit_id:
                call.backup_unit_ids = [uid for uid in call.backup_unit_ids if uid != unit.unit_id]
                unit.status = "Available"
                unit.speed_kmh = 24.0 if self.auto_simulate else 0.0
                unit.assigned_call_id = None
                unit.target_hospital_id = None
                unit.route_points = []
                unit.hospital_route_points = []
                return True
            return self.clear_call(call.call_id)
        if action == "set_hospital":
            if not hospital_id:
                return False
            return self.assign_hospital(call.call_id, hospital_id)
        return False

    def navigation_summary(self, unit_id: str) -> dict:
        """Compute active turn/leg navigation summary for an ambulance MDT."""
        unit = self.find_unit(unit_id)
        if not unit:
            return {
                "leg": "Standby",
                "instruction": "No active unit found.",
                "distance_km": 0.0,
                "eta_min": None,
                "bearing_deg": 0.0,
                "direction": "N",
                "target_name": "",
                "target_lat": None,
                "target_lon": None,
                "route_points": [],
            }
        call = self.find_call(unit.assigned_call_id)
        hospital = self.find_hospital(unit.target_hospital_id) or (
            self.find_hospital(call.hospital_id) if call else None
        )
        if unit.status == "En Route" and call:
            pts = list(unit.route_points) if unit.route_points else [[unit.lat, unit.lon], [call.lat, call.lon]]
            if pts and [pts[0][0], pts[0][1]] != [unit.lat, unit.lon]:
                pts = [[unit.lat, unit.lon], *[[p[0], p[1]] for p in pts]]
            else:
                pts = [[p[0], p[1]] for p in pts]
            dist = unit.route_distance_km if unit.route_distance_km is not None else round(
                haversine_km(unit.lat, unit.lon, call.lat, call.lon), 2
            )
            brg = round(bearing_degrees(unit.lat, unit.lon, call.lat, call.lon), 1)
            compass = cardinal_direction(brg)
            eta = self.unit_eta_minutes(unit)
            return {
                "leg": "To Scene",
                "instruction": f"Head {compass} ({dist:.1f} km) to {call.location}",
                "distance_km": round(float(dist), 2),
                "eta_min": eta,
                "bearing_deg": brg,
                "direction": compass,
                "target_name": call.location,
                "target_lat": call.lat,
                "target_lon": call.lon,
                "route_points": pts,
            }
        if unit.status == "On Scene" and call:
            return {
                "leg": "On Scene",
                "instruction": f"On scene at {call.location} — stabilize patient and start transport when ready",
                "distance_km": 0.0,
                "eta_min": 0,
                "bearing_deg": 0.0,
                "direction": "N",
                "target_name": hospital.name if hospital else call.location,
                "target_lat": hospital.lat if hospital else call.lat,
                "target_lon": hospital.lon if hospital else call.lon,
                "route_points": (
                    [[call.lat, call.lon], [hospital.lat, hospital.lon]] if hospital else []
                ),
            }
        if unit.status == "Transporting" and hospital:
            raw_pts = unit.route_points or unit.hospital_route_points
            pts = [[p[0], p[1]] for p in raw_pts] if raw_pts else [[unit.lat, unit.lon], [hospital.lat, hospital.lon]]
            if pts and pts[0] != [unit.lat, unit.lon]:
                pts = [[unit.lat, unit.lon], *pts]
            dist = unit.route_distance_km if unit.route_distance_km is not None else round(
                haversine_km(unit.lat, unit.lon, hospital.lat, hospital.lon), 2
            )
            brg = round(bearing_degrees(unit.lat, unit.lon, hospital.lat, hospital.lon), 1)
            compass = cardinal_direction(brg)
            eta = self.unit_eta_minutes(unit)
            return {
                "leg": "To Hospital",
                "instruction": f"Transport {compass} ({dist:.1f} km) to {hospital.name}",
                "distance_km": round(float(dist), 2),
                "eta_min": eta,
                "bearing_deg": brg,
                "direction": compass,
                "target_name": hospital.name,
                "target_lat": hospital.lat,
                "target_lon": hospital.lon,
                "route_points": pts,
            }
        return {
            "leg": "Standby",
            "instruction": "Available on station patrol — awaiting 112 dispatch",
            "distance_km": 0.0,
            "eta_min": None,
            "bearing_deg": round(unit.heading_deg, 1),
            "direction": cardinal_direction(unit.heading_deg),
            "target_name": "Patrol Sector",
            "target_lat": unit.home_lat,
            "target_lon": unit.home_lon,
            "route_points": [],
        }

    def assign_hospital(self, call_id: str, hospital_id: str) -> bool:
        call = self.find_call(call_id)
        hospital = self.find_hospital(hospital_id)
        if not call or not hospital or hospital.status == "Divert":
            return False
        call.hospital_id = hospital.hospital_id
        call.add_milestone("Hospital Routed", call.assigned_unit_id or "operator", hospital.name)
        if unit := self.find_unit(call.assigned_unit_id):
            unit.target_hospital_id = hospital.hospital_id
            unit.hospital_route_points = []
            if unit.status == "Transporting":
                unit.route_points = []
                unit.route_distance_km = None
                unit.route_eta_min = None
        return True

    def clear_call(self, call_id: str) -> bool:
        call = self.find_call(call_id)
        if not call:
            return False
        call.status = "Cleared"
        call.add_milestone("Cleared", call.assigned_unit_id or "operator", "Call closed")
        for uid in [call.assigned_unit_id, *call.backup_unit_ids]:
            if unit := self.find_unit(uid):
                unit.status = "Available"
                unit.speed_kmh = 24.0 if self.auto_simulate else 0.0
                unit.assigned_call_id = None
                unit.target_hospital_id = None
                unit.scene_ticks = 0
                unit.route_points = []
                unit.hospital_route_points = []
                unit.route_distance_km = None
                unit.route_eta_min = None
        return True

    def recall_unit(self, call_id: str, unit_id: str | None = None) -> bool:
        """Unassign/recall a dispatched unit back to Available without closing the incident."""
        call = self.find_call(call_id)
        if not call or call.status == "Cleared":
            return False
        target_uid = unit_id or call.assigned_unit_id
        if not target_uid:
            return False
        if unit := self.find_unit(target_uid):
            unit.status = "Available"
            unit.speed_kmh = 24.0 if self.auto_simulate else 0.0
            unit.assigned_call_id = None
            unit.target_hospital_id = None
            unit.scene_ticks = 0
            unit.route_points = []
            unit.hospital_route_points = []
            unit.route_distance_km = None
            unit.route_eta_min = None
        if target_uid in call.backup_unit_ids:
            call.backup_unit_ids = [uid for uid in call.backup_unit_ids if uid != target_uid]
        elif target_uid == call.assigned_unit_id:
            if call.backup_unit_ids:
                call.assigned_unit_id = call.backup_unit_ids.pop(0)
            else:
                call.assigned_unit_id = None
                call.status = "Queued"
                call.acknowledged = False
        call.add_milestone("Unit Recalled", target_uid, "Returned to service")
        return True

    def merge_calls(self, primary_call_id: str, duplicate_call_id: str) -> bool:
        """Merge a duplicate 112 incident into the primary active call and close the duplicate."""
        if primary_call_id == duplicate_call_id:
            return False
        primary = self.find_call(primary_call_id)
        dup = self.find_call(duplicate_call_id)
        if not primary or not dup or primary.status == "Cleared" or dup.status == "Cleared":
            return False
        if dup.caller_phone and dup.caller_phone != primary.caller_phone:
            primary.add_note("Duplicate Caller", f"Merged {dup.call_id} callback {dup.caller_phone}: {dup.complaint}")
        else:
            primary.add_note("Duplicate Merge", f"Merged {dup.call_id}: {dup.complaint}")
        primary.add_milestone("Merged Call", "operator", f"Merged duplicate {dup.call_id}")
        dup.add_milestone("Cleared", "operator", f"Merged into {primary.call_id}")
        return self.clear_call(dup.call_id)

    def set_unit_out_of_service(self, unit_id: str, out_of_service: bool) -> bool:
        """Place an idle unit Out of Service or return it to Available patrol."""
        unit = self.find_unit(unit_id)
        if not unit:
            return False
        if out_of_service:
            if unit.status != "Available":
                return False
            unit.status = "Out of Service"
            unit.speed_kmh = 0.0
            return True
        if unit.status == "Out of Service":
            unit.status = "Available"
            unit.speed_kmh = 24.0 if self.auto_simulate else 0.0
            return True
        return False

    def set_hospital_activation(
        self, call_id: str, *, ed_activation: str | None = None, ed_bay: str | None = None
    ) -> EmergencyCall | None:
        call = self.find_call(call_id)
        if not call:
            return None
        if ed_activation is not None:
            call.ed_activation = str(ed_activation).strip()[:64]
        if ed_bay is not None:
            call.ed_bay = str(ed_bay).strip()[:48]
        label = " / ".join(p for p in (call.ed_activation, call.ed_bay) if p) or "Cleared"
        call.add_milestone("Hospital Activation", "ED", label)
        return call

    @staticmethod
    def _milestone_ts(call: EmergencyCall, state_name: str) -> datetime | None:
        raw = next((m.get("at") for m in call.milestones if m.get("state") == state_name), None)
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None

    def response_sla_metrics(self) -> dict:
        """Compute live 911 response-time KPIs across active and cleared calls."""
        ack_secs: list[float] = []
        scene_secs: list[float] = []
        for c in self.calls:
            try:
                t_recv = datetime.fromisoformat(c.received_at)
            except ValueError:
                continue
            t_disp = self._milestone_ts(c, "Dispatched")
            t_ack = self._milestone_ts(c, "Crew Acknowledged")
            t_scene = self._milestone_ts(c, "On Scene")
            if t_disp and t_ack and t_ack >= t_disp:
                ack_secs.append((t_ack - t_disp).total_seconds())
            if t_scene and t_recv and t_scene >= t_recv:
                scene_secs.append((t_scene - t_recv).total_seconds())
        return {
            "total_calls": len(self.calls),
            "active_calls": sum(c.status != "Cleared" for c in self.calls),
            "p1_active": sum(c.status != "Cleared" and c.priority == "P1 Critical" for c in self.calls),
            "escalated_calls": sum(c.status != "Cleared" and c.escalation_level != "Standard" for c in self.calls),
            "avg_ack_sec": round(sum(ack_secs) / len(ack_secs), 1) if ack_secs else None,
            "avg_scene_min": round((sum(scene_secs) / len(scene_secs)) / 60.0, 2) if scene_secs else None,
        }

    def export_incidents(self) -> list[dict]:
        """Return audit-ready incident rows with timestamps, SLA timings, and hospital routing."""
        rows = []
        for c in self.calls:
            t_disp = self._milestone_ts(c, "Dispatched")
            t_ack = self._milestone_ts(c, "Crew Acknowledged")
            t_scene = self._milestone_ts(c, "On Scene")
            t_clear = self._milestone_ts(c, "Cleared")
            rows.append({
                "call_id": c.call_id,
                "priority": c.priority,
                "determinant_code": c.determinant_code,
                "status": c.status,
                "complaint": c.complaint,
                "location": c.location,
                "lat": c.lat,
                "lon": c.lon,
                "location_source": c.location_source,
                "caller_phone": c.caller_phone,
                "assigned_unit_id": c.assigned_unit_id or "",
                "backup_unit_ids": ",".join(c.backup_unit_ids),
                "hospital_id": c.hospital_id or "",
                "ed_activation": c.ed_activation,
                "ed_bay": c.ed_bay,
                "escalation_level": c.escalation_level,
                "received_at": c.received_at,
                "dispatched_at": t_disp.isoformat(timespec="seconds") if t_disp else "",
                "acknowledged_at": t_ack.isoformat(timespec="seconds") if t_ack else "",
                "on_scene_at": t_scene.isoformat(timespec="seconds") if t_scene else "",
                "patient_contact_at": c.patient_contact_at or "",
                "cleared_at": t_clear.isoformat(timespec="seconds") if t_clear else "",
            })
        return rows

    def add_call_note(self, call_id: str, author: str, text: str) -> bool:
        call = self.find_call(call_id)
        if not call:
            return False
        call.add_note(author, text)
        return True

    def update_hospital_capacity(
        self,
        hospital_id: str,
        *,
        status: str | None = None,
        ed_beds_free: int | None = None,
        icu_beds_free: int | None = None,
    ) -> Hospital | None:
        hospital = self.find_hospital(hospital_id)
        if not hospital:
            return None
        if status in {"Open", "Busy", "Divert"}:
            prev = hospital.status
            hospital.status = status
            if status == "Divert" and prev != "Divert":
                for c in self.calls:
                    if c.status != "Cleared" and c.hospital_id == hospital.hospital_id:
                        c.add_milestone("ED Divert Alert", hospital.hospital_id, f"{hospital.name} went on Divert")
                        c.add_note("Dispatch", f"ALERT: {hospital.name} placed ED on DIVERT — select alternate hospital.")
        if ed_beds_free is not None:
            hospital.ed_beds_free = max(0, min(999, int(ed_beds_free)))
        if icu_beds_free is not None:
            hospital.icu_beds_free = max(0, min(999, int(icu_beds_free)))
        return hospital

    def unit_eta_minutes(self, unit: Ambulance) -> int | None:
        if unit.status in {"En Route", "Transporting"} and unit.route_eta_min is not None:
            return unit.route_eta_min
        if unit.status == "En Route" and (call := self.find_call(unit.assigned_call_id)):
            return eta_minutes(haversine_km(unit.lat, unit.lon, call.lat, call.lon), unit.speed_kmh)
        if unit.status == "Transporting" and (hospital := self.find_hospital(unit.target_hospital_id)):
            return eta_minutes(haversine_km(unit.lat, unit.lon, hospital.lat, hospital.lon), unit.speed_kmh)
        return None

    def step(self, dt_seconds: float = 1.0) -> None:
        """Advance live ambulance positions and, when in simulation mode, synthetic incidents."""
        if not self.running or not self.auto_simulate:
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

    def to_dict(self) -> dict:
        """Serialize CAD state for durable SQLite persistence across relay restarts."""
        return {
            "running": self.running,
            "auto_simulate": self.auto_simulate,
            "production_mode": self.production_mode,
            "tick_count": self.tick_count,
            "center_lat": self.center_lat,
            "center_lon": self.center_lon,
            "next_call_num": self._next_call_num,
            "sample_index": self._sample_index,
            "hospitals": [
                {
                    "hospital_id": h.hospital_id, "name": h.name, "capability": h.capability,
                    "lat": h.lat, "lon": h.lon, "ed_beds_free": h.ed_beds_free,
                    "icu_beds_free": h.icu_beds_free, "status": h.status, "source": h.source,
                    "exchange_facility": h.exchange_facility,
                }
                for h in self.hospitals
            ],
            "ambulances": [
                {
                    "unit_id": u.unit_id, "tier": u.tier, "crew": u.crew,
                    "lat": u.lat, "lon": u.lon, "home_lat": u.home_lat, "home_lon": u.home_lon,
                    "status": u.status, "speed_kmh": u.speed_kmh, "heading_deg": u.heading_deg,
                    "assigned_call_id": u.assigned_call_id, "target_hospital_id": u.target_hospital_id,
                    "scene_ticks": u.scene_ticks, "patrol_phase": u.patrol_phase,
                    "route_points": u.route_points, "hospital_route_points": u.hospital_route_points,
                    "route_distance_km": u.route_distance_km, "route_eta_min": u.route_eta_min,
                }
                for u in self.ambulances
            ],
            "calls": [
                {
                    "call_id": c.call_id, "priority": c.priority, "complaint": c.complaint,
                    "location": c.location, "lat": c.lat, "lon": c.lon,
                    "received_at": c.received_at, "status": c.status,
                    "assigned_unit_id": c.assigned_unit_id, "hospital_id": c.hospital_id,
                    "cleared_ticks": c.cleared_ticks, "caller_phone": c.caller_phone,
                    "location_source": c.location_source, "triage_notes": c.triage_notes,
                    "acknowledged": c.acknowledged, "triage_protocol": c.triage_protocol,
                    "determinant_code": c.determinant_code, "pai_instructions": c.pai_instructions,
                    "backup_unit_ids": c.backup_unit_ids, "escalation_level": c.escalation_level,
                    "ed_activation": c.ed_activation, "ed_bay": c.ed_bay,
                    "uncertainty_m": c.uncertainty_m, "patient_contact_at": c.patient_contact_at,
                    "milestones": c.milestones, "notes": c.notes,
                }
                for c in self.calls
            ],
        }

    @classmethod
    def from_dict(cls, data: dict) -> DispatchCenter:
        """Restore a persisted CAD workspace from SQLite JSON."""
        hospitals = [Hospital(**row) for row in data.get("hospitals", [])]
        ambulances = [
            Ambulance(
                **{
                    **row,
                    "route_points": [tuple(pt) for pt in row.get("route_points", [])],
                    "hospital_route_points": [tuple(pt) for pt in row.get("hospital_route_points", [])],
                }
            )
            for row in data.get("ambulances", [])
        ]
        calls = [EmergencyCall(**row) for row in data.get("calls", [])]
        return cls(
            calls=calls,
            ambulances=ambulances,
            hospitals=hospitals,
            running=bool(data.get("running", True)),
            auto_simulate=bool(data.get("auto_simulate", True)),
            production_mode=bool(data.get("production_mode", False)),
            tick_count=int(data.get("tick_count", 0)),
            center_lat=float(data.get("center_lat", DEFAULT_CENTER[0])),
            center_lon=float(data.get("center_lon", DEFAULT_CENTER[1])),
            _next_call_num=int(data.get("next_call_num", 412)),
            _sample_index=int(data.get("sample_index", 0)),
        )

    def _advance_unit(self, unit: Ambulance, dt_seconds: float) -> None:
        if unit.status == "Available":
            unit.patrol_phase += 0.14 * dt_seconds
            target_lat = unit.home_lat + 0.0035 * math.sin(unit.patrol_phase)
            target_lon = unit.home_lon + 0.0042 * math.cos(unit.patrol_phase * 0.7)
            unit.heading_deg = bearing_degrees(unit.lat, unit.lon, target_lat, target_lon)
            unit.lat, unit.lon = target_lat, target_lon
            unit.speed_kmh = 24.0
            return
        call = self.find_call(unit.assigned_call_id)
        if not call:
            unit.status = "Available"
            return
        if unit.status == "En Route":
            if self._advance_along_route(unit, call.lat, call.lon, dt_seconds):
                unit.status = "On Scene"
                unit.speed_kmh = 0.0
                unit.scene_ticks = 0
                unit.route_points = []
                unit.route_eta_min = None
                call.status = "On Scene"
        elif unit.status == "On Scene":
            unit.scene_ticks += 1
            if unit.scene_ticks >= 6:
                hospital = self.find_hospital(unit.target_hospital_id) or self.nearby_hospitals(call.lat, call.lon)[0][0]
                unit.target_hospital_id = hospital.hospital_id
                call.hospital_id = hospital.hospital_id
                unit.status = "Transporting"
                unit.speed_kmh = 54.0
                unit.route_points = list(unit.hospital_route_points)
                unit.route_eta_min = None
                call.status = "Transporting"
        elif unit.status == "Transporting":
            hospital = self.find_hospital(unit.target_hospital_id)
            if not hospital:
                self.clear_call(call.call_id)
                return
            if self._advance_along_route(unit, hospital.lat, hospital.lon, dt_seconds):
                self.clear_call(call.call_id)

    @classmethod
    def _advance_along_route(
        cls, unit: Ambulance, fallback_lat: float, fallback_lon: float, dt_seconds: float
    ) -> bool:
        step_km = (max(20.0, unit.speed_kmh) / 3600.0) * dt_seconds * 6.0
        while unit.route_points:
            next_lat, next_lon = unit.route_points[0]
            dist_km = haversine_km(unit.lat, unit.lon, next_lat, next_lon)
            if dist_km <= step_km:
                unit.heading_deg = bearing_degrees(unit.lat, unit.lon, next_lat, next_lon)
                unit.lat, unit.lon = next_lat, next_lon
                step_km -= dist_km
                unit.route_points.pop(0)
            else:
                unit.heading_deg = bearing_degrees(unit.lat, unit.lon, next_lat, next_lon)
                fraction = step_km / dist_km
                unit.lat += (next_lat - unit.lat) * fraction
                unit.lon += (next_lon - unit.lon) * fraction
                if unit.route_eta_min is not None:
                    rem = sum(
                        haversine_km(a[0], a[1], b[0], b[1])
                        for a, b in zip([(unit.lat, unit.lon), *unit.route_points], unit.route_points)
                    )
                    unit.route_eta_min = eta_minutes(rem, unit.speed_kmh)
                return False
        return cls._move_toward(unit, fallback_lat, fallback_lon, step_km)

    @staticmethod
    def _move_toward(unit: Ambulance, target_lat: float, target_lon: float, step_km: float) -> bool:
        dist_km = haversine_km(unit.lat, unit.lon, target_lat, target_lon)
        unit.heading_deg = bearing_degrees(unit.lat, unit.lon, target_lat, target_lon)
        if dist_km <= step_km or dist_km < 0.05:
            unit.lat, unit.lon = target_lat, target_lon
            return True
        fraction = step_km / dist_km
        unit.lat += (target_lat - unit.lat) * fraction
        unit.lon += (target_lon - unit.lon) * fraction
        return False
