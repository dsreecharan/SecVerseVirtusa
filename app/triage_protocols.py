from __future__ import annotations

TRIAGE_PROTOCOLS: dict[str, dict] = {
    "cardiac_arrest": {
        "title": "Cardiac / Respiratory Arrest",
        "code": "E-01",
        "default_priority": "P1 Critical",
        "tier": "ALS/CCT",
        "activation": "Cardiac Arrest Resus",
        "pai": [
            "Lay patient flat on firm surface and bare the chest immediately.",
            "Start chest compressions: push hard and fast center of chest at 100-120/min (5-6 cm deep).",
            "Send bystander for nearest AED and apply pads as soon as it arrives.",
        ],
    },
    "chest_pain": {
        "title": "Chest Pain / Suspected ACS-STEMI",
        "code": "D-01",
        "default_priority": "P1 Critical",
        "tier": "ALS",
        "activation": "Code STEMI",
        "pai": [
            "Keep patient seated at rest; do not allow walking or exertion.",
            "Ask about aspirin allergy; if safe and alert, chew 300-325 mg aspirin unless contraindicated.",
            "Prepare prescribed nitroglycerin if BP is not low; monitor for sudden collapse.",
        ],
    },
    "stroke": {
        "title": "Stroke / Acute Neurological Deficit (FAST)",
        "code": "D-02",
        "default_priority": "P1 Critical",
        "tier": "ALS",
        "activation": "Code Stroke",
        "pai": [
            "Note exact Last Known Well (LKW) clock time for thrombolysis/thrombectomy window.",
            "Keep airway clear; give NOTHING by mouth (NPO) due to aspiration risk.",
            "Support head/shoulders slightly elevated or recovery position if vomiting.",
        ],
    },
    "respiratory": {
        "title": "Severe Dyspnea / Respiratory Distress",
        "code": "D-03",
        "default_priority": "P1 Critical",
        "tier": "ALS",
        "activation": "Airway / Resus",
        "pai": [
            "Position patient upright leaning slightly forward; loosen tight collar/clothing.",
            "Assist patient with their prescribed rescue inhaler/spacer if available.",
            "Alert caller to notify immediately if speech fails or lips turn bluish.",
        ],
    },
    "trauma": {
        "title": "Major Trauma / Severe Hemorrhage",
        "code": "D-04",
        "default_priority": "P1 Critical",
        "tier": "ALS",
        "activation": "Trauma Alert",
        "pai": [
            "Apply continuous firm direct pressure to arterial/heavy bleeding using clean cloth.",
            "If catastrophic limb bleeding persists, apply tourniquet 5-8 cm proximal to wound.",
            "Do NOT move head or neck unless in immediate fire/traffic danger; prevent hypothermia.",
        ],
    },
    "anaphylaxis": {
        "title": "Severe Allergic Reaction / Anaphylaxis",
        "code": "D-05",
        "default_priority": "P1 Critical",
        "tier": "ALS",
        "activation": "Airway / Resus",
        "pai": [
            "Help caller locate and administer patient's epinephrine auto-injector into outer mid-thigh.",
            "Keep patient lying flat with legs elevated (or upright if breathing is difficult).",
            "Unlock outer doors and watch closely for wheezing or swelling.",
        ],
    },
    "seizure": {
        "title": "Active Seizure / Status Epilepticus",
        "code": "C-01",
        "default_priority": "P2 Urgent",
        "tier": "ALS",
        "activation": "",
        "pai": [
            "Clear hard/sharp objects around patient; cushion the head.",
            "Do NOT restrain movements and do NOT put anything inside the mouth.",
            "Roll onto side (recovery position) once jerking stops; time seizure duration.",
        ],
    },
    "obstetric": {
        "title": "Obstetric Emergency / Imminent Delivery",
        "code": "C-02",
        "default_priority": "P2 Urgent",
        "tier": "ALS",
        "activation": "OB / NICU Alert",
        "pai": [
            "Gather clean towels and blanket; coach slow breathing between contractions.",
            "Do NOT pull baby or cut cord; support baby's head gently as crowning occurs.",
            "Note severe bleeding, cord prolapse, or premature gestation immediately.",
        ],
    },
    "burns": {
        "title": "Thermal / Chemical Burns",
        "code": "C-03",
        "default_priority": "P2 Urgent",
        "tier": "ALS",
        "activation": "Trauma Alert",
        "pai": [
            "Cool thermal burn under cool running water for 10-20 minutes; NEVER apply ice or butter.",
            "Brush off dry chemicals before flushing; remove jewelry/rings early before swelling.",
            "Cover loosely with sterile non-stick dressing or clean cling film.",
        ],
    },
    "medical": {
        "title": "General Medical / Injury Assessment",
        "code": "A-01",
        "default_priority": "P3 Routine",
        "tier": "BLS",
        "activation": "",
        "pai": [
            "Keep patient comfortable and gather current medication list and allergies for the crew.",
            "Ensure house/gate lights are on and someone meets the ambulance at the entrance.",
        ],
    },
}


def evaluate_triage(
    protocol: str,
    *,
    conscious: bool = True,
    breathing: bool = True,
    severe_bleeding: bool = False,
) -> dict:
    """Evaluate structured AMPDS-style triage determinants and Pre-Arrival Instructions."""
    key = protocol if protocol in TRIAGE_PROTOCOLS else "medical"
    meta = TRIAGE_PROTOCOLS[key]
    if not breathing:
        cardiac = TRIAGE_PROTOCOLS["cardiac_arrest"]
        return {
            "protocol": key,
            "title": meta["title"],
            "determinant_code": "E-01",
            "priority": "P1 Critical",
            "recommended_tier": "ALS/CCT",
            "lights_and_sirens": True,
            "activation_hint": "Cardiac Arrest Resus",
            "pai_instructions": cardiac["pai"],
        }
    if not conscious or severe_bleeding or meta["default_priority"] == "P1 Critical":
        pai = list(meta["pai"])
        if severe_bleeding and key != "trauma":
            pai = [TRIAGE_PROTOCOLS["trauma"]["pai"][0], *pai]
        return {
            "protocol": key,
            "title": meta["title"],
            "determinant_code": meta["code"] if meta["code"].startswith(("D", "E")) else "D-09",
            "priority": "P1 Critical",
            "recommended_tier": meta["tier"] if meta["tier"] != "BLS" else "ALS",
            "lights_and_sirens": True,
            "activation_hint": meta["activation"] or ("Trauma Alert" if severe_bleeding else "Airway / Resus"),
            "pai_instructions": pai,
        }
    return {
        "protocol": key,
        "title": meta["title"],
        "determinant_code": meta["code"],
        "priority": meta["default_priority"],
        "recommended_tier": meta["tier"],
        "lights_and_sirens": meta["default_priority"] != "P3 Routine",
        "activation_hint": meta["activation"],
        "pai_instructions": list(meta["pai"]),
    }


def list_protocols_summary() -> list[dict]:
    """Return UI-ready protocol options with default codes and Pre-Arrival Instructions."""
    return [
        {
            "id": key,
            "title": item["title"],
            "code": item["code"],
            "default_priority": item["default_priority"],
            "tier": item["tier"],
            "activation": item["activation"],
            "pai": item["pai"],
        }
        for key, item in TRIAGE_PROTOCOLS.items()
    ]
