from __future__ import annotations

import gc
import json
from dataclasses import dataclass
from pathlib import Path

from app.settings import Settings, offline_environment

CLINICAL_MODELS = {
    "medication": "genzeonplatform/healthcare-brain-medication-ner",
    "procedure": "genzeonplatform/healthcare-brain-procedure-surgery-ner",
    "finding": "genzeonplatform/healthcare-brain-clinical-findings-ner",
    "vital": "genzeonplatform/healthcare-brain-vitals-ner",
}


@dataclass(frozen=True)
class Entity:
    kind: str
    label: str
    text: str
    start: int
    end: int
    model: str
    version: str
    score: float | None = None


class ClinicalModels:
    def __init__(self, settings: Settings):
        offline_environment()
        import spacy
        import spacy_transformers  # Registers the serialized transformer's spaCy factories.
        import torch
        from transformers import AutoModelForTokenClassification, AutoTokenizer, pipeline

        torch.set_num_threads(4)
        self.pipelines = {}
        self.load_warnings: list[str] = []
        want_gpu = settings.execution_mode == "gpu"
        use_cuda = want_gpu and torch.cuda.is_available()
        self.device = "cuda" if use_cuda else "cpu"
        self.gpu_note = (
            "Clinical NER running on CPU (PyTorch CPU runtime installed)"
            if want_gpu and not use_cuda
            else ""
        )
        pipeline_device = 0 if use_cuda else -1
        if use_cuda:
            spacy.prefer_gpu()
        else:
            spacy.require_cpu()
        directories = {"medication": "medication-ner", "procedure": "procedure-ner", "vital": "vitals-ner"}
        for kind, directory in directories.items():
            local = settings.asset(f"clinical/{directory}/model.safetensors").parent
            try:
                tokenizer = AutoTokenizer.from_pretrained(local, local_files_only=True, trust_remote_code=False)
                model = AutoModelForTokenClassification.from_pretrained(
                    local, local_files_only=True, trust_remote_code=False, use_safetensors=True,
                    low_cpu_mem_usage=False).eval()
                tokenizer.model_max_length = min(tokenizer.model_max_length, model.config.max_position_embeddings)
                runner = pipeline("token-classification", model=model, tokenizer=tokenizer,
                                  aggregation_strategy="first", device=pipeline_device)
                self.pipelines[kind] = runner, self._revision(local, "config.json")
            except (MemoryError, OSError, RuntimeError) as error:
                self.load_warnings.append(f"{directory}: {type(error).__name__}: {error}")
            finally:
                gc.collect()
        findings = settings.asset("clinical/findings-ner/config.cfg").parent
        settings.asset("clinical/findings-ner/transformer/model")
        self.findings = None
        self.findings_version = self._revision(findings, "meta.json")
        try:
            self.findings = spacy.load(findings)
        except (MemoryError, OSError, RuntimeError) as error:
            self.load_warnings.append(f"findings-ner: {type(error).__name__}: {error}")
        finally:
            gc.collect()
        self._last_extraction: tuple[str, tuple[Entity, ...]] | None = None

    @staticmethod
    def _revision(directory: Path, filename: str) -> str:
        metadata = directory / ".cache" / "huggingface" / "download" / f"{filename}.metadata"
        if metadata.is_file():
            return metadata.read_text(encoding="utf-8").splitlines()[0]
        local = json.loads((directory / filename).read_text(encoding="utf-8"))
        return str(local.get("version") or "local checkpoint")

    def extract(self, text: str) -> list[Entity]:
        import torch

        if self._last_extraction and text == self._last_extraction[0]:
            return list(self._last_extraction[1])
        entities = []
        with torch.inference_mode():
            for kind, (runner, version) in self.pipelines.items():
                for match in runner(text, stride=32):
                    start, end = int(match["start"]), int(match["end"])
                    entities.append(Entity(kind, str(match["entity_group"]), text[start:end], start, end,
                                           CLINICAL_MODELS[kind], version, float(match["score"])))
            if self.findings is not None:
                for span in self.findings(text).ents:
                    entities.append(Entity("finding", span.label_, span.text, span.start_char, span.end_char,
                                           CLINICAL_MODELS["finding"], self.findings_version))
        entities.sort(key=lambda entity: (entity.start, entity.end, entity.kind))
        self._last_extraction = text, tuple(entities)
        return entities

    def clear_cached_transcript(self) -> None:
        self._last_extraction = None
