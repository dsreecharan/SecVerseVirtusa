from __future__ import annotations

import pytest

from app.clinical.models import ClinicalModels
from app.settings import Settings
from scripts.benchmark_suite import (
    FINDING_TIME_CASES,
    MEDICATION_CASES,
    PROCEDURE_CASES,
    VITAL_CASES,
    evaluate_audio_pipeline,
    evaluate_charting_and_exchange,
    evaluate_commands_and_workflows,
    evaluate_extraction_cases,
)


@pytest.fixture(scope="module")
def clinical_models() -> ClinicalModels:
    return ClinicalModels(Settings.local())


def test_comprehensive_medication_extraction_and_edge_cases(clinical_models: ClinicalModels):
    report = evaluate_extraction_cases(MEDICATION_CASES, models=clinical_models)
    assert report["failures"] == [], f"Medication failures: {report['failures']}"
    assert report["precision"] == 1.0
    assert report["recall"] == 1.0


def test_comprehensive_procedure_extraction_and_edge_cases(clinical_models: ClinicalModels):
    report = evaluate_extraction_cases(PROCEDURE_CASES, models=clinical_models)
    assert report["failures"] == [], f"Procedure failures: {report['failures']}"
    assert report["precision"] == 1.0
    assert report["recall"] == 1.0


def test_comprehensive_vital_extraction_and_edge_cases(clinical_models: ClinicalModels):
    report = evaluate_extraction_cases(VITAL_CASES, models=clinical_models)
    assert report["failures"] == [], f"Vital failures: {report['failures']}"
    assert report["precision"] == 1.0
    assert report["recall"] == 1.0


def test_comprehensive_findings_rural_indian_and_temporal_cases(clinical_models: ClinicalModels):
    report = evaluate_extraction_cases(FINDING_TIME_CASES, models=clinical_models)
    assert report["failures"] == [], f"Finding/time failures: {report['failures']}"
    assert report["precision"] == 1.0
    assert report["recall"] == 1.0


def test_comprehensive_voice_commands_and_workflow_state_machine(clinical_models: ClinicalModels):
    wf = evaluate_commands_and_workflows(models=clinical_models)
    assert wf["command_misses"] == []
    assert wf["command_accuracy"] == 1.0
    assert wf["workflow_passed"] == wf["workflow_total"], wf["workflow_checks"]


def test_comprehensive_charting_pdf_fhir_and_relay(clinical_models: ClinicalModels):
    chart = evaluate_charting_and_exchange(models=clinical_models)
    assert chart["export_status"] == "REVIEWED"
    assert chart["integrity_ok"] is True
    assert all(chart["pdf_checks"].values()), chart["pdf_checks"]
    assert all(chart["fhir_checks"].values()), chart["fhir_checks"]
    assert chart["relay_and_dispatch_ok"] is True


def test_comprehensive_real_audio_pipeline_accuracy_and_speed():
    audio = evaluate_audio_pipeline(Settings.local())
    assert audio["wake_tpr"] >= 1.0
    assert audio["wake_fpr"] == 0.0
    assert audio["vad_pure_siren_fp_frames"].startswith("0/")
    assert audio["clean_canonical_wer"] <= 0.10
    assert audio["noisy_8db_canonical_wer"] <= 0.12
