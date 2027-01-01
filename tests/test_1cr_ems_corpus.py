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
