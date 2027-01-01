"""Verification of the 1-crore (10,000,000) synthetic EMS encounter corpus across situations, procedures, meds, vitals & allergies."""
from __future__ import annotations

from scripts.generate_1cr_ems_corpus import ONE_CRORE, synthesize_encounter, verify_sample


def test_one_crore_corpus_addressing_and_uniqueness():
    assert ONE_CRORE == 10_000_000
    low = synthesize_encounter(0)
    mid = synthesize_encounter(4_999_999)
    high = synthesize_encounter(9_999_999)
    assert low["turns"] != mid["turns"] != high["turns"]


def test_stratified_sample_across_one_crore_parses_100_percent():
    summary = verify_sample(count=2000)
    assert summary["verified_samples"] == 2000
    assert summary["unique_samples"] == 2000
    assert summary["pass_rate"] == 1.0, summary["failures"]


def test_global_medication_dosage_and_procedure_datasets_integrated():
    from app.clinical.events import extract_events, global_procedure_terms
    from app.clinical.medication import common_dosages, global_drug_catalog, identity

    generics, brands, synonyms, dosages = global_drug_catalog()
    assert len(generics) >= 17000
    assert len(brands) >= 4900
    assert len(synonyms) >= 1000
    assert len(dosages) >= 4500
    assert len(global_procedure_terms()) >= 400

    assert identity("pethidine")["candidate"] == "meperidine"
    assert identity("glibenclamide")["candidate"] == "glyburide"
    assert identity("metamizole")["candidate"] == "metamizole"
    assert len(common_dosages("ceftriaxone")) >= 1

    for med_stmt, expected_concept, expected_dose in (
        ("Meropenem 1000 mg infused intravenously.", "meropenem", "1000"),
        ("Ketamine 50 mg pushed IV.", "ketamine", "50"),
        ("Oxytocin 10 units given intramuscularly.", "oxytocin", "10"),
        ("Pethidine 50 mg pushed IV.", "meperidine", "50"),
        ("Metamizole 500 mg given orally.", "metamizole", "500"),
    ):
        ev, = extract_events(med_stmt, [])
        assert ev["kind"] == "medication"
        assert ev["medication_identity"]["candidate"] == expected_concept
        assert ev["fields"]["dose"] == expected_dose
        assert ev["unresolved"] == []

    for proc_stmt, expected_lbl in (
        ("Tube thoracostomy performed on left chest.", "Tube thoracostomy"),
        ("Pericardiocentesis performed.", "Pericardiocentesis"),
        ("Cesarean section performed.", "Cesarean section"),
        ("Synchronized cardioversion delivered.", "Synchronized cardioversion"),
        ("Hemodialysis started.", "Hemodialysis"),
        ("Coronary angiography performed.", "Coronary angiography"),
    ):
        ev, = extract_events(proc_stmt, [])
        assert ev["kind"] == "procedure"
        assert ev["label"] == expected_lbl
        assert ev["assertion"] == "completed"
