"""Fetch and curate open-access global medication, dosage, brand synonym, and procedure datasets into config/."""
from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config"

_SCD_DOSE_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(MG|MCG|G|ML|UNT|MEQ|HR|ACTUAT|%)\b", re.I)
_ROUTE_WORDS = {
    "oral": ("oral", "orally"),
    "intravenous": ("injectable", "injection", "intravenous"),
    "intramuscular": ("intramuscular",),
    "subcutaneous": ("subcutaneous",),
    "inhalation": ("inhalant", "inhalation", "metered dose", "nasal spray"),
    "sublingual": ("sublingual",),
    "topical": ("topical", "cream", "ointment", "gel"),
    "rectal": ("rectal", "suppository"),
    "ophthalmic": ("ophthalmic",),
    "otic": ("otic",),
}


def _get_json(url: str, timeout: int = 30, retries: int = 2) -> dict | list:
    req = urllib.request.Request(url, headers={"User-Agent": "SecVerse-Edge-DatasetCurator/1.0"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            if attempt >= retries:
                raise


def fetch_rxnav_concepts() -> tuple[set[str], set[str], dict[str, set[str]]]:
    """Download RxNav active generic ingredients (IN/PIN), brand names (BN), and clinical drug dosages (SCD)."""
    ingredients: set[str] = set()
    brands: set[str] = set()
    dosages: dict[str, set[str]] = {}

    for tty in ("IN", "PIN"):
        data = _get_json(f"https://rxnav.nlm.nih.gov/REST/allconcepts.json?tty={tty}", timeout=60)
        for row in data.get("minConceptGroup", {}).get("minConcept", []):
            name = (row.get("name") or "").strip().casefold()
            if 2 < len(name) <= 64 and re.fullmatch(r"[a-z0-9][a-z0-9\s\-()/]*", name):
                ingredients.add(name)

    bn_data = _get_json("https://rxnav.nlm.nih.gov/REST/allconcepts.json?tty=BN", timeout=60)
    for row in bn_data.get("minConceptGroup", {}).get("minConcept", []):
        name = (row.get("name") or "").strip().casefold()
        if 3 <= len(name) <= 40 and re.fullmatch(r"[a-z][a-z0-9\s\-]*", name) and "/" not in name:
            brands.add(name)

    scd_data = _get_json("https://rxnav.nlm.nih.gov/REST/allconcepts.json?tty=SCD", timeout=90)
    for row in scd_data.get("minConceptGroup", {}).get("minConcept", []):
        full = (row.get("name") or "").strip()
        m = _SCD_DOSE_RE.search(full)
        if not m:
            continue
        head = full[:m.start()].strip().casefold()
        if not head or "/" in head or not re.fullmatch(r"[a-z][a-z\s\-]{2,40}", head):
            continue
        dose_txt = f"{m.group(1)} {m.group(2).lower() if m.group(2).upper() != 'ML' else 'mL'}"
        dosages.setdefault(head, set()).add(dose_txt)

    return ingredients, brands, dosages


def fetch_chembl_global_drugs() -> tuple[set[str], dict[str, str]]:
    """Fetch international approved generics & trade synonyms from ChEMBL with fast timeout fallback."""
    generics: set[str] = set()
    synonyms: dict[str, str] = {}
    offset = 0
    limit = 250
    while offset < 4000:
        url = f"https://www.ebi.ac.uk/chembl/api/data/molecule.json?max_phase=4&limit={limit}&offset={offset}"
        try:
            page = _get_json(url, timeout=8, retries=0)
        except Exception:
            break
        mols = page.get("molecules") or []
        for mol in mols:
            pref = (mol.get("pref_name") or "").strip().casefold()
            if not pref or len(pref) < 3 or len(pref) > 50 or not re.fullmatch(r"[a-z0-9][a-z0-9\s\-]*", pref):
                continue
            generics.add(pref)
            for syn in mol.get("molecule_synonyms") or []:
                s_type = (syn.get("syn_type") or "").upper()
                s_txt = (syn.get("molecule_synonym") or "").strip().casefold()
                if (
                    s_type in {"INN", "BAN", "USAN", "JAN", "TRADE_NAME", "USP"}
                    and 3 <= len(s_txt) <= 36
                    and s_txt != pref
                    and re.fullmatch(r"[a-z][a-z0-9\s\-]*", s_txt)
                ):
                    synonyms.setdefault(s_txt, pref)
        if not page.get("page_meta", {}).get("next"):
            break
        offset += limit
    return generics, synonyms


def fetch_nlm_rxterms_dosages() -> tuple[set[str], dict[str, set[str]]]:
    """Fetch NLM ClinicalTables RxTerms drugs, strengths, forms, and routes across the alphabet."""
    drugs: set[str] = set()
    dosages: dict[str, set[str]] = {}
    for ch in "abcdefghijklmnopqrstuvwxyz":
        try:
            res = _get_json(
                f"https://clinicaltables.nlm.nih.gov/api/rxterms/v3/search?terms={ch}&maxList=250&ef=STRENGTHS_AND_FORMS,DISPLAY_NAME",
                timeout=8,
                retries=1,
            )
            if isinstance(res, list) and len(res) >= 4:
                names = res[1] or []
                ef = res[2] or {}
                forms_list = ef.get("STRENGTHS_AND_FORMS") or []
                for idx, raw_name in enumerate(names):
                    base = re.sub(r"\s*\(.*?\)\s*", "", str(raw_name)).strip().casefold()
                    if 3 <= len(base) <= 45 and re.fullmatch(r"[a-z][a-z0-9\s\-]*", base):
                        drugs.add(base)
                        if idx < len(forms_list) and forms_list[idx]:
                            for strength in forms_list[idx][:6]:
                                s = str(strength).strip()
                                if s:
                                    dosages.setdefault(base, set()).add(s)
        except Exception:
            continue
    return drugs, dosages


def fetch_global_procedures() -> set[str]:
    """Download standardized medical/surgical/clinical procedures from NLM ClinicalTables (+ optional OLS MAxO)."""
    procs: set[str] = set()
    # 1) NLM ClinicalTables procedures & HCPCS procedures across a-z (fast & reliable)
    for endpoint in ("procedures", "hcpcs"):
        for ch in "abcdefghijklmnopqrstuvwxyz":
            try:
                res = _get_json(
                    f"https://clinicaltables.nlm.nih.gov/api/{endpoint}/v3/search?terms={ch}&maxList=200",
                    timeout=8,
                    retries=1,
                )
                if isinstance(res, list) and len(res) >= 4 and isinstance(res[3], list):
                    for row in res[3]:
                        if row and isinstance(row[0], str):
                            lbl = row[0].strip()
                            if 4 <= len(lbl) <= 65 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\s,\-/()]+", lbl):
                                procs.add(lbl.casefold())
            except Exception:
                continue
    # 2) Optional EMBL-EBI OLS4 Medical Action Ontology (MAxO) if reachable quickly
    for page_num in range(6):
        url = f"https://www.ebi.ac.uk/ols4/api/ontologies/maxo/terms?size=200&page={page_num}"
        try:
            data = _get_json(url, timeout=8, retries=0)
        except Exception:
            break
        terms = (data.get("_embedded") or {}).get("terms") or []
        if not terms:
            break
        for term in terms:
            lbl = (term.get("label") or "").strip()
            if not lbl or ":" in lbl or lbl.lower().startswith("obsolete"):
                continue
            if 4 <= len(lbl) <= 65 and not lbl.endswith("action") and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\s,\-/()]+", lbl):
                procs.add(lbl.casefold())
        meta = data.get("page") or {}
        if page_num + 1 >= int(meta.get("totalPages", 0)):
            break
    return procs


def main() -> int:
    CONFIG.mkdir(parents=True, exist_ok=True)
    print("Fetching RxNav (IN, PIN, BN, SCD)...", flush=True)
    rx_ing, rx_brands, rx_dosages = fetch_rxnav_concepts()
    print(f"  RxNav: {len(rx_ing)} ingredients, {len(rx_brands)} brands, {len(rx_dosages)} dosage profiles", flush=True)

    print("Fetching NLM RxTerms strengths & forms...", flush=True)
    rxt_drugs, rxt_dosages = fetch_nlm_rxterms_dosages()
    for d_name, d_set in rxt_dosages.items():
        rx_dosages.setdefault(d_name, set()).update(d_set)
    print(f"  RxTerms: {len(rxt_drugs)} drugs, {len(rxt_dosages)} dosage profiles", flush=True)

    print("Fetching ChEMBL globally approved drugs & international synonyms...", flush=True)
    ch_gen, ch_syn = fetch_chembl_global_drugs()
    print(f"  ChEMBL: {len(ch_gen)} approved generics, {len(ch_syn)} synonyms", flush=True)

    print("Fetching global procedures (NLM ClinicalTables + MAxO)...", flush=True)
    procs = fetch_global_procedures()
    print(f"  Procedures: {len(procs)} standardized terms", flush=True)

    med_file = CONFIG / "global-medications.json"
    med_payload = {
        "sources": [
            "NLM RxNav allconcepts (IN, PIN, BN, SCD)",
            "NLM ClinicalTables RxTerms v3 (strengths & dosage forms)",
            "EMBL-EBI ChEMBL / NLM standardized procedures",
        ],
        "generics": sorted(rx_ing | ch_gen | rxt_drugs),
        "brands": sorted(rx_brands),
        "synonyms": dict(sorted(ch_syn.items())),
        "dosage_examples": {k: sorted(v)[:8] for k, v in sorted(rx_dosages.items())},
    }
    med_file.write_text(json.dumps(med_payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    proc_file = CONFIG / "global-procedures.txt"
    proc_file.write_text("\n".join(sorted(procs)) + "\n", encoding="utf-8")
    print(f"Saved {med_file} ({med_file.stat().st_size // 1024} KB) and {proc_file} ({proc_file.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
