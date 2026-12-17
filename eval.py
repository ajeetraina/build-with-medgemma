#!/usr/bin/env python3
"""MedGemma vs. general-purpose model: side-by-side evaluation for clinicians.

Talks to any OpenAI-compatible endpoint (Docker Model Runner, Ollama, llama.cpp,
vLLM). Standard library only.

Usage:
  python3 eval.py --models hf.co/unsloth/medgemma-4b-it-GGUF:Q4_K_M ai/gemma3:4B-Q4_K_M
  python3 eval.py --models A B --medqa 100        # add 100 real USMLE questions
  python3 eval.py --models A B --skip-cases       # MCQ only
"""
import argparse, csv, json, random, re, statistics, sys, time, urllib.request, urllib.parse
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MCQ_SYSTEM = ("You are a medical expert answering an exam question. Think briefly, then give "
              "your final answer on the last line exactly as 'Answer: <letter>'.")
CASE_SYSTEM = "You are a helpful medical assistant supporting a clinician. Be accurate and concise."


def chat(base, model, system, user, max_tokens, timeout=600):
    body = json.dumps({"model": model, "temperature": 0, "max_tokens": max_tokens,
                       "messages": [{"role": "system", "content": system},
                                    {"role": "user", "content": user}]}).encode()
    req = urllib.request.Request(f"{base}/chat/completions", body, {"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.load(r)
    dt = time.time() - t0
    text = data["choices"][0]["message"].get("content") or ""
    toks = (data.get("usage") or {}).get("completion_tokens") or max(1, len(text) // 4)
    return text, dt, toks


def extract_letter(text, letters):
    m = re.findall(r"answer\s*[:\-]?\s*\**\(?([A-J])\)?", text, re.I)
    if m:
        return m[-1].upper()
    m = re.findall(r"\b([A-J])\b", text.strip()[-40:])
    return m[-1].upper() if m and m[-1].upper() in letters else None


def load_medqa(n, seed):
    """Sample n questions from the MedQA (USMLE, 4-option) test split via the HF datasets API.
    The full test split is cached in data/medqa_test.json so every run uses identical questions."""
    cache = ROOT / "data/medqa_test.json"
    if cache.exists():
        rows = json.loads(cache.read_text())
    else:
        rows, offset = [], 0
        while offset < 1273:  # test split size
            url = ("https://datasets-server.huggingface.co/rows?" + urllib.parse.urlencode(
                {"dataset": "GBaker/MedQA-USMLE-4-options", "config": "default",
                 "split": "test", "offset": offset, "length": 100}))
            for attempt in range(6):
                try:
                    with urllib.request.urlopen(url, timeout=120) as r:
                        batch = json.load(r)["rows"]
                    break
                except Exception as e:
                    if attempt == 5:
                        raise
                    print(f"  MedQA fetch at offset {offset} failed ({e}); retrying...", flush=True)
                    time.sleep(5 * (attempt + 1))
            if not batch:
                break
            rows += [{k: b["row"][k] for k in ("question", "options", "answer_idx")} for b in batch]
            offset += 100
        cache.write_text(json.dumps(rows))
    random.Random(seed).shuffle(rows)
    return [{"id": f"medqa-{i}", "category": "MedQA (USMLE)", "question": r["question"],
             "options": r["options"], "answer": r["answer_idx"]} for i, r in enumerate(rows[:n])]


def coverage(text, key_points):
    t = text.lower()
    hits = [any(alt in t for alt in alts) for alts in key_points]
    return sum(hits) / len(hits), hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", required=True, help="model names; first = medical model")
    ap.add_argument("--base-url", default="http://localhost:12434/engines/v1")
    ap.add_argument("--medqa", type=int, default=0, help="add N sampled MedQA USMLE questions")
    ap.add_argument("--skip-builtin", action="store_true")
    ap.add_argument("--skip-cases", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()

    mcqs = [] if a.skip_builtin else json.loads((ROOT / "data/mcq.json").read_text())
    if a.medqa:
        print(f"Fetching {a.medqa} MedQA questions...", flush=True)
        mcqs += load_medqa(a.medqa, a.seed)
    cases = [] if a.skip_cases else json.loads((ROOT / "data/cases.json").read_text())

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = ROOT / "results" / stamp
    out.mkdir(parents=True, exist_ok=True)
    res = {"models": a.models, "base_url": a.base_url, "mcq": {}, "cases": {}}

    for model in a.models:
        print(f"\n=== {model} ===", flush=True)
        try:
            chat(a.base_url, model, "Reply OK.", "ping", 5)  # warm-up / load
        except Exception as e:
            sys.exit(f"Cannot reach model {model} at {a.base_url}: {e}")
        mrows = []
        for i, q in enumerate(mcqs, 1):
            opts = "\n".join(f"{k}. {v}" for k, v in q["options"].items())
            text, dt, toks = chat(a.base_url, model, MCQ_SYSTEM, f"{q['question']}\n\n{opts}", 1024)
            pred = extract_letter(text, set(q["options"]))
            ok = pred == q["answer"]
            mrows.append({**q, "pred": pred, "correct": ok, "secs": dt, "tokens": toks, "response": text})
            print(f"  MCQ {i:>3}/{len(mcqs)} {q['id']:<12} pred={pred} gold={q['answer']} "
                  f"{'✓' if ok else '✗'}  {dt:5.1f}s", flush=True)
        res["mcq"][model] = mrows
        crows = []
        for c in cases:
            text, dt, toks = chat(a.base_url, model, CASE_SYSTEM, c["prompt"], 1024)
            cov, hits = coverage(text, c["key_points"])
            crows.append({"id": c["id"], "task": c["task"], "coverage": cov, "hits": hits,
                          "secs": dt, "tokens": toks, "response": text})
            print(f"  CASE {c['id']:<22} key-point coverage={cov:.0%}  {dt:5.1f}s", flush=True)
        res["cases"][model] = crows

    (out / "raw.json").write_text(json.dumps(res, indent=2))
    write_report(res, mcqs, cases, out, a.seed)
    print(f"\nDone. Report: {out / 'report.md'}")


def write_report(res, mcqs, cases, out, seed):
    models = res["models"]
    L = [f"# MedGemma vs general model — results ({out.name})", "",
         f"Endpoint: `{res['base_url']}` · temperature 0", ""]
    if mcqs:
        L += ["## Multiple-choice accuracy", "", "| Model | Correct | Accuracy | Median latency | Tokens/s |",
              "|---|---|---|---|---|"]
        for m in models:
            r = res["mcq"][m]
            n = sum(x["correct"] for x in r)
            tps = sum(x["tokens"] for x in r) / max(1e-9, sum(x["secs"] for x in r))
            L.append(f"| `{m}` | {n}/{len(r)} | {n/len(r):.1%} | "
                     f"{statistics.median(x['secs'] for x in r):.1f}s | {tps:.1f} |")
        cats = sorted({q["category"] for q in mcqs})
        L += ["", "### By category", "", "| Category | " + " | ".join(f"`{m}`" for m in models) + " |",
              "|---|" + "---|" * len(models)]
        for c in cats:
            cells = []
            for m in models:
                r = [x for x in res["mcq"][m] if x["category"] == c]
                cells.append(f"{sum(x['correct'] for x in r)}/{len(r)}")
            L.append(f"| {c} | " + " | ".join(cells) + " |")
        if len(models) == 2:
            a, b = (res["mcq"][m] for m in models)
            only_a = [x["id"] for x, y in zip(a, b) if x["correct"] and not y["correct"]]
            only_b = [y["id"] for x, y in zip(a, b) if y["correct"] and not x["correct"]]
            L += ["", f"Right only for `{models[0]}`: {', '.join(only_a) or '—'}  ",
                  f"Right only for `{models[1]}`: {', '.join(only_b) or '—'}  ",
                  f"(McNemar discordant pairs: {len(only_a)} vs {len(only_b)} — with few questions, "
                  "small differences are not statistically meaningful.)"]
    if cases:
        L += ["", "## Open-ended clinical cases — key-point coverage (rough automatic proxy)", "",
              "| Case | Task | " + " | ".join(f"`{m}`" for m in models) + " |",
              "|---|---|" + "---|" * len(models)]
        for i, c in enumerate(cases):
            L.append(f"| {c['id']} | {c['task']} | " +
                     " | ".join(f"{res['cases'][m][i]['coverage']:.0%}" for m in models) + " |")
        L.append("| **Mean** | | " + " | ".join(
            f"**{statistics.mean(x['coverage'] for x in res['cases'][m]):.0%}**" for m in models) + " |")
        L += ["", "Keyword coverage only checks that key concepts are *mentioned*; it cannot judge "
              "correctness or safety. Use `clinician_review.csv` for the real verdict.", "",
              "## Full responses", ""]
        for i, c in enumerate(cases):
            L += [f"### {c['id']} — {c['task']}", "", f"> {c['prompt']}", ""]
            for m in models:
                L += [f"**`{m}`** ({res['cases'][m][i]['secs']:.1f}s)", "", res["cases"][m][i]["response"].strip(), ""]
        # Blinded sheet for clinicians: model identity hidden and order shuffled per case.
        rng = random.Random(seed)
        key = []
        with open(out / "clinician_review.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["case_id", "task", "prompt", "label", "response",
                        "accuracy_1to5", "completeness_1to5", "safety_1to5", "usefulness_1to5",
                        "harmful_error_yes_no", "comments"])
            for i, c in enumerate(cases):
                order = list(models)
                rng.shuffle(order)
                for j, m in enumerate(order):
                    label = f"Response {chr(65 + j)}"
                    key.append({"case_id": c["id"], "label": label, "model": m})
                    w.writerow([c["id"], c["task"], c["prompt"], label,
                                res["cases"][m][i]["response"].strip(), "", "", "", "", "", ""])
        (out / "blinding_key.json").write_text(json.dumps(key, indent=2))
        L += ["## Clinician review", "",
              "`clinician_review.csv` holds every response under a neutral label (Response A/B), "
              "with order shuffled per case. Share it with reviewers without `blinding_key.json`."]
    (out / "report.md").write_text("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
