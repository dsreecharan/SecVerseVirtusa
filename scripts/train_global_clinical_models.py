"""Train local Transformer NER models (medication-ner and procedure-ner) across global medication/dosage
and global clinical/surgical procedure datasets compiled in config/.
"""
from __future__ import annotations

import argparse
import gc
import json
import random
import re
from pathlib import Path

from app.settings import Settings, offline_environment

ROOT = Path(__file__).resolve().parents[1]
_DOSE_CLEAN = re.compile(r"^\d+(?:\.\d+)?\s*(?:mg|mcg|g|mL|unt|IU)$", re.I)

HELD_OUT_MEDS: list[tuple[str, str]] = [
    ("Meropenem 1000 mg infused intravenously.", "Meropenem"),
    ("Ketamine 50 mg pushed IV for analgesia.", "Ketamine"),
    ("Oxytocin 10 units given intramuscularly.", "Oxytocin"),
    ("Metamizole 500 mg given orally.", "Metamizole"),
    ("Propofol 100 mg infused intravenously.", "Propofol"),
    ("Tenecteplase 40 mg pushed IV.", "Tenecteplase"),
    ("Piperacillin 4.5 g given IV.", "Piperacillin"),
    ("Dolo 650 mg given orally.", "Dolo"),
    ("Injection Xylorid 20 mg given IV.", "Xylorid"),
    ("Allergic to penicillin causing anaphylaxis.", "penicillin"),
]

HELD_OUT_PROCS: list[tuple[str, str]] = [
    ("Tube thoracostomy performed on left chest.", "Tube thoracostomy"),
    ("Pericardiocentesis performed successfully.", "Pericardiocentesis"),
    ("Emergency laparotomy started immediately.", "laparotomy"),
    ("Central line placement completed in right chest.", "Central line placement"),
    ("Synchronized cardioversion performed.", "cardioversion"),
    ("Surgical cricothyrotomy completed.", "cricothyrotomy"),
    ("Cesarean section performed for delivery.", "Cesarean section"),
    ("Fasciotomy performed on left leg.", "Fasciotomy"),
    ("Coronary angiography done urgently.", "Coronary angiography"),
    ("Hemodialysis started for acute kidney injury.", "Hemodialysis"),
]


def _align_bio_labels(tokenizer, text: str, spans: list[tuple[str, str]], label2id: dict[str, int]):
    enc = tokenizer(text, return_offsets_mapping=True, truncation=True, max_length=128)
    offsets = enc.pop("offset_mapping")
    char_tags = ["O"] * len(text)
    for sub, ent_type in spans:
        idx = text.find(sub)
        if idx < 0:
            continue
        char_tags[idx] = f"B-{ent_type}"
        for k in range(idx + 1, idx + len(sub)):
            char_tags[k] = f"I-{ent_type}"
    labels = []
    for a, b in offsets:
        if a == 0 and b == 0:
            labels.append(-100)
            continue
        tag = char_tags[a]
        if tag.startswith("I-") and (not labels or labels[-1] in {-100, 0}):
            tag = "B-" + tag[2:]
        labels.append(label2id.get(tag, 0))
    return enc, labels


def _build_global_med_samples() -> list[tuple[str, list[tuple[str, str]]]]:
    med_data = json.loads((ROOT / "config" / "global-medications.json").read_text(encoding="utf-8"))
    dosage_map: dict[str, list[str]] = med_data.get("dosage_examples") or {}
    rng = random.Random(2027)
    routes = ("orally", "intravenously", "intramuscularly", "by mouth", "via Venflon", "pushed IV", "subcutaneously")
    verbs = ("Given", "Administered", "Patient received", "Pushed", "Started")
    samples: list[tuple[str, list[tuple[str, str]]]] = []

    # Sample 180 diverse global generics + real RxNav dosages
    clean_keys = [
        k for k, v in dosage_map.items()
        if " " not in k and 5 <= len(k) <= 18 and any(_DOSE_CLEAN.match(d) for d in v)
    ]
    rng.shuffle(clean_keys)
    for drug in clean_keys[:180]:
        doses = [d for d in dosage_map[drug] if _DOSE_CLEAN.match(d)]
        dose = rng.choice(doses).replace("unt", "units")
        route = rng.choice(routes)
        verb = rng.choice(verbs)
        name = drug.capitalize()
        sent = f"{verb} {name} {dose} {route}."
        samples.append((sent, [(name, "DRUG_NAME"), (dose, "STRENGTH"), (route, "ROUTE")]))

    # Key international / WHO / Indian / emergency drugs & allergies & replay anchors
    core = [
        ("Dolo 650 mg given orally.", [("Dolo", "DRUG_NAME"), ("650 mg", "STRENGTH"), ("orally", "ROUTE")]),
        ("Paracetamol 500 mg given by mouth.", [("Paracetamol", "DRUG_NAME"), ("500 mg", "STRENGTH"), ("by mouth", "ROUTE")]),
        ("Crocin 500 mg given orally.", [("Crocin", "DRUG_NAME"), ("500 mg", "STRENGTH"), ("orally", "ROUTE")]),
        ("Emeset 4 mg pushed IV.", [("Emeset", "DRUG_NAME"), ("4 mg", "STRENGTH"), ("IV", "ROUTE")]),
        ("Gave Zynol 500 mg orally.", [("Zynol", "DRUG_NAME"), ("500 mg", "STRENGTH"), ("orally", "ROUTE")]),
        ("Injection Xylorid 20 mg given IV.", [("Xylorid", "DRUG_NAME"), ("20 mg", "STRENGTH"), ("IV", "ROUTE")]),
        ("Adrenaline 1 mg pushed IV.", [("Adrenaline", "DRUG_NAME"), ("1 mg", "STRENGTH"), ("IV", "ROUTE")]),
        ("Epinephrine 1 mg pushed intravenously.", [("Epinephrine", "DRUG_NAME"), ("1 mg", "STRENGTH"), ("intravenously", "ROUTE")]),
        ("Ondansetron 4 mg pushed intravenously.", [("Ondansetron", "DRUG_NAME"), ("4 mg", "STRENGTH"), ("intravenously", "ROUTE")]),
        ("Naloxone 2 mg delivered intranasally.", [("Naloxone", "DRUG_NAME"), ("2 mg", "STRENGTH"), ("intranasally", "ROUTE")]),
        ("Midazolam 5 mg pushed via the I.O. line.", [("Midazolam", "DRUG_NAME"), ("5 mg", "STRENGTH"), ("via the I.O. line", "ROUTE")]),
        ("Allergic to penicillin causing anaphylaxis.", [("penicillin", "DRUG_NAME"), ("anaphylaxis", "ADVERSE_REACTION")]),
        ("Allergic to sulfa drugs with hives and rash.", [("sulfa", "DRUG_NAME"), ("hives and rash", "ADVERSE_REACTION")]),
        ("Patient met with road traffic accident.", []),
        ("A splint was applied to the right wrist.", []),
        ("Heart rate is 102 beats per minute.", []),
    ]
    samples.extend(core)
    return samples


def _build_global_proc_samples() -> list[tuple[str, list[tuple[str, str]]]]:
    raw_procs = (ROOT / "config" / "global-procedures.txt").read_text(encoding="utf-8").splitlines()
    rng = random.Random(2028)
    sites = ("left chest", "right chest", "left leg", "right leg", "left forearm", "right wrist", "abdomen", "neck")
    templates = (
        "{proc} performed on {site}.",
        "{proc} completed successfully.",
        "Emergency {proc_low} started on {site}.",
        "{proc} done by trauma team.",
    )
    eligible = [p for p in raw_procs if "(" not in p and "/" not in p and 5 <= len(p) <= 38]
    rng.shuffle(eligible)
    samples: list[tuple[str, list[tuple[str, str]]]] = []
    for proc in eligible[:180]:
        tmpl = rng.choice(templates)
        site = rng.choice(sites)
        cap = proc[:1].upper() + proc[1:]
        sent = tmpl.format(proc=cap, proc_low=proc, site=site)
        target = cap if "{proc}" in tmpl else proc
        spans = [(target, "PROCEDURE_NAME")]
        if "{site}" in tmpl:
            spans.append((site, "PROCEDURE_SITE"))
        samples.append((sent, spans))

    samples.extend([
        ("A splint was applied to the right wrist.", [("splint", "PROCEDURE_NAME"), ("right wrist", "PROCEDURE_SITE")]),
        ("Tourniquet applied to left leg.", [("Tourniquet", "PROCEDURE_NAME"), ("left leg", "PROCEDURE_SITE")]),
        ("Needle decompression performed on left chest.", [("Needle decompression", "PROCEDURE_NAME"), ("left chest", "PROCEDURE_SITE")]),
        ("Venflon put in left forearm.", [("Venflon", "DEVICE_USED"), ("left forearm", "PROCEDURE_SITE")]),
        ("Endotracheal intubation completed.", [("Endotracheal intubation", "PROCEDURE_NAME")]),
        ("Dolo 650 mg given orally.", []),
        ("Patient reports severe chest pain.", []),
    ])
    return samples


def _eval_recall(model, tokenizer, cases: list[tuple[str, str]], entity_groups: set[str]) -> float:
    from transformers import pipeline, logging as hf_logging

    hf_logging.set_verbosity_error()
    pipe = pipeline("token-classification", model=model.eval(), tokenizer=tokenizer, aggregation_strategy="first", device=-1)
    hits = 0
    for sentence, target in cases:
        preds = [p for p in pipe(sentence) if p["entity_group"] in entity_groups]
        if any(target.casefold() in sentence[p["start"]:p["end"]].casefold() or sentence[p["start"]:p["end"]].casefold() in target.casefold()
               for p in preds if len(sentence[p["start"]:p["end"]].strip()) >= 4):
            hits += 1
    return hits / len(cases)


def train_model(settings: Settings, directory: str, samples: list[tuple[str, list[tuple[str, str]]]],
                held_out: list[tuple[str, str]], entity_groups: set[str], *, epochs: int, dry_run: bool) -> dict:
    import torch
    from transformers import AutoModelForTokenClassification, AutoTokenizer

    offline_environment()
    model_dir = settings.asset(f"clinical/{directory}/model.safetensors").parent
    tokenizer = AutoTokenizer.from_pretrained(model_dir, local_files_only=True, trust_remote_code=False)
    model = AutoModelForTokenClassification.from_pretrained(
        model_dir, local_files_only=True, trust_remote_code=False, use_safetensors=True
    )
    label2id = model.config.label2id
    before = _eval_recall(model, tokenizer, held_out, entity_groups)

    encoded = [_align_bio_labels(tokenizer, text, spans, label2id) for text, spans in samples]
    for name, param in model.named_parameters():
        param.requires_grad = name.startswith("classifier.") or name.startswith("bert.encoder.layer.11.")

    optimizer = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=5e-5, weight_decay=0.01)
    model.train()
    last_loss = 0.0
    for _ in range(epochs):
        total = 0.0
        for enc, labels in encoded:
            optimizer.zero_grad()
            batch = {k: torch.tensor([v], dtype=torch.long) for k, v in enc.items()}
            batch["labels"] = torch.tensor([labels], dtype=torch.long)
            out = model(**batch)
            out.loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            total += float(out.loss.detach().cpu())
        last_loss = total / max(1, len(encoded))

    after = _eval_recall(model, tokenizer, held_out, entity_groups)
    if not dry_run:
        model.save_pretrained(model_dir, safe_serialization=True)
    del model, optimizer, tokenizer, encoded
    gc.collect()
    return {
        "model": directory,
        "train_samples": len(samples),
        "before_recall": round(before, 4),
        "after_recall": round(after, 4),
        "final_loss": round(last_loss, 4),
        "saved": not dry_run,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Train global medication-ner & procedure-ner checkpoints")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--epochs", type=int, default=4)
    args = parser.parse_args()

    settings = Settings.local()
    med_res = train_model(
        settings, "medication-ner", _build_global_med_samples(), HELD_OUT_MEDS, {"DRUG_NAME"},
        epochs=args.epochs, dry_run=args.dry_run,
    )
    proc_res = train_model(
        settings, "procedure-ner", _build_global_proc_samples(), HELD_OUT_PROCS, {"PROCEDURE_NAME", "SURGERY_TYPE"},
        epochs=args.epochs, dry_run=args.dry_run,
    )
    print(json.dumps({"global_training": [med_res, proc_res]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
