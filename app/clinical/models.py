from __future__ import annotations

import gc
import json
import os
from dataclasses import dataclass
from pathlib import Path

import numpy as np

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


class _OnnxTokenClassifier:
    """Fast INT8 ONNX token-classification runner with BIO 'first'-subword aggregation."""

    def __init__(self, directory: Path, providers: list[str]):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        cfg = json.loads((directory / "config.json").read_text(encoding="utf-8"))
        self.id2label: dict[int, str] = {int(k): str(v) for k, v in (cfg.get("id2label") or {}).items()}
        self.max_len = min(512, int(cfg.get("max_position_embeddings", 512) or 512))
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()

        opts = ort.SessionOptions()
        threads = min(6, max(4, (os.cpu_count() or 4)))
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(
            str(directory / "model.int8.onnx"),
            sess_options=opts,
            providers=providers,
        )
        self.provider = "CUDA" if "CUDAExecutionProvider" in self.session.get_providers() else "CPU"
        self.cls_id = self.tokenizer.token_to_id("[CLS]") or 101
        self.sep_id = self.tokenizer.token_to_id("[SEP]") or 102

    @staticmethod
    def _softmax(logits: np.ndarray) -> np.ndarray:
        shifted = logits - np.max(logits, axis=-1, keepdims=True)
        exps = np.exp(shifted)
        return exps / np.sum(exps, axis=-1, keepdims=True)

    def __call__(self, text: str, stride: int = 32) -> list[dict]:
        if not text or not text.strip():
            return []
        encoded = self.tokenizer.encode(text, add_special_tokens=False)
        ids = encoded.ids
        if not ids:
            return []
        offsets = encoded.offsets
        word_ids = encoded.word_ids

        content_limit = max(16, self.max_len - 2)
        step = max(8, content_limit - max(0, stride))
        # Keep the first prediction seen per content token index across windows.
        best_preds: dict[int, tuple[str, float]] = {}

        start_idx = 0
        while start_idx < len(ids):
            end_idx = min(len(ids), start_idx + content_limit)
            win_ids = [self.cls_id, *ids[start_idx:end_idx], self.sep_id]
            input_ids = np.asarray([win_ids], dtype=np.int64)
            mask = np.ones_like(input_ids, dtype=np.int64)
            logits = self.session.run(None, {"input_ids": input_ids, "attention_mask": mask})[0][0]
            probs = self._softmax(logits[1:-1])
            pred_ids = np.argmax(probs, axis=-1)
            for local_i, token_i in enumerate(range(start_idx, end_idx)):
                if token_i not in best_preds:
                    pid = int(pred_ids[local_i])
                    best_preds[token_i] = (self.id2label.get(pid, "O"), float(probs[local_i, pid]))
            if end_idx >= len(ids):
                break
            start_idx += step

        # HF "first" aggregation: take the first subword prediction for each whole word.
        word_preds: list[tuple[int, int, str, float]] = []
        seen_words: set[int] = set()
        word_spans: dict[int, tuple[int, int]] = {}
        for idx, wid in enumerate(word_ids):
            if wid is None:
                continue
            s_off, e_off = offsets[idx]
            if e_off <= s_off:
                continue
            if wid not in word_spans:
                word_spans[wid] = (s_off, e_off)
            else:
                word_spans[wid] = (min(word_spans[wid][0], s_off), max(word_spans[wid][1], e_off))
        for idx, wid in enumerate(word_ids):
            if wid is None or wid in seen_words or wid not in word_spans:
                continue
            seen_words.add(wid)
            tag, score = best_preds.get(idx, ("O", 0.0))
            s_off, e_off = word_spans[wid]
            word_preds.append((s_off, e_off, tag, score))

        groups: list[dict] = []
        active: dict | None = None
        for s_off, e_off, tag, score in word_preds:
            if tag == "O" or "-" not in tag:
                if active is not None:
                    groups.append(active)
                    active = None
                continue
            bio, group = tag.split("-", 1)
            if bio == "I" and active is not None and active["entity_group"] == group:
                active["end"] = e_off
                active["_scores"].append(score)
                active["score"] = float(sum(active["_scores"]) / len(active["_scores"]))
            else:
                if active is not None:
                    groups.append(active)
                active = {"entity_group": group, "start": s_off, "end": e_off, "score": score, "_scores": [score]}
        if active is not None:
            groups.append(active)
        for g in groups:
            g.pop("_scores", None)
        return groups


class ClinicalModels:
    def __init__(self, settings: Settings):
        import onnxruntime as ort

        offline_environment()
        self.pipelines: dict[str, tuple[_OnnxTokenClassifier, str]] = {}
        self.findings: tuple[_OnnxTokenClassifier, str] | None = None
        self.load_warnings: list[str] = []

        has_ort_cuda = "CUDAExecutionProvider" in ort.get_available_providers()
        want_gpu = settings.execution_mode == "gpu"
        use_cuda = want_gpu and has_ort_cuda
        providers = ["CUDAExecutionProvider", "CPUExecutionProvider"] if use_cuda else ["CPUExecutionProvider"]
        self.device = "cuda" if use_cuda else "cpu"
        self.gpu_note = (
            "Clinical NER running INT8 ONNX on CPU (CPU ONNX Runtime installed)"
            if want_gpu and not use_cuda
            else ""
        )

        directories = {
            "medication": "medication-ner",
            "procedure": "procedure-ner",
            "vital": "vitals-ner",
        }
        for kind, directory in directories.items():
            local = settings.asset(f"clinical/{directory}/model.int8.onnx").parent
            try:
                runner = _OnnxTokenClassifier(local, providers)
                runner("Patient", stride=32)
                self.pipelines[kind] = runner, self._revision(local, "config.json")
            except (MemoryError, OSError, RuntimeError, ValueError) as error:
                self.load_warnings.append(f"{directory}: {type(error).__name__}: {error}")
            finally:
                gc.collect()

        findings_dir = settings.asset("clinical/findings-ner/model.int8.onnx").parent
        self.findings_version = self._revision(findings_dir, "meta.json")
        try:
            findings_runner = _OnnxTokenClassifier(findings_dir, providers)
            findings_runner("Patient reports pain.", stride=32)
            self.findings = (findings_runner, self.findings_version)
        except (MemoryError, OSError, RuntimeError, ValueError) as error:
            self.load_warnings.append(f"findings-ner: {type(error).__name__}: {error}")
        finally:
            gc.collect()
        self._last_extraction: tuple[str, tuple[Entity, ...]] | None = None

    @staticmethod
    def _revision(directory: Path, filename: str) -> str:
        metadata = directory / ".cache" / "huggingface" / "download" / f"{filename}.metadata"
        if metadata.is_file():
            return metadata.read_text(encoding="utf-8").splitlines()[0]
        target = directory / filename
        if not target.is_file():
            target = directory / "config.json"
        local = json.loads(target.read_text(encoding="utf-8"))
        return str(local.get("version") or "local checkpoint")

    def extract(self, text: str) -> list[Entity]:
        if self._last_extraction and text == self._last_extraction[0]:
            return list(self._last_extraction[1])
        entities: list[Entity] = []
        for kind, (runner, version) in self.pipelines.items():
            for match in runner(text, stride=32):
                start, end = int(match["start"]), int(match["end"])
                entities.append(
                    Entity(kind, str(match["entity_group"]), text[start:end], start, end,
                           CLINICAL_MODELS[kind], version, float(match["score"]))
                )
        if self.findings is not None:
            f_runner, f_ver = self.findings
            for match in f_runner(text, stride=32):
                start, end = int(match["start"]), int(match["end"])
                entities.append(
                    Entity("finding", str(match["entity_group"]), text[start:end], start, end,
                           CLINICAL_MODELS["finding"], f_ver, float(match["score"]))
                )
        entities.sort(key=lambda entity: (entity.start, entity.end, entity.kind))
        self._last_extraction = text, tuple(entities)
        return entities

    def clear_cached_transcript(self) -> None:
        self._last_extraction = None
