#!/usr/bin/env python3
"""MedGemma vs. generic Gemma 3: head-to-head medical evaluation.

Part 1  MedQA (USMLE-style MCQs): auto-scored accuracy, 95% CI, paired McNemar test.
Part 2  Open-ended clinical cases: side-by-side answers for clinician review.
Both models run through Docker Model Runner's OpenAI-compatible API.

Usage:
  python3 compare.py                 # 200 MedQA questions + all cases
  python3 compare.py -n 1273         # full MedQA test set
  python3 compare.py --models ai/medgemma:27b-q4_K_M ai/gemma3:27b-q4_K_M
"""
import argparse, json, math, random, re, time
from pathlib import Path
import requests

HERE = Path(__file__).parent
API = "http://localhost:12434/engines/v1/chat/completions"

MCQ_SYSTEM = ("You are a medical expert taking a board exam. Think briefly, then end "
              "your reply with a final line of the form 'Answer: X' where X is A, B, C or D.")
CASE_SYSTEM = ("You are assisting a licensed physician. Be concise, clinically precise, "
               "and flag red flags and uncertainty.")

CASES = [
    ("Chest pain triage",
     "58-year-old man, diabetic, smoker. 40 min of substernal pressure radiating to left jaw, "
     "diaphoretic. BP 150/90, HR 98. ECG: 2 mm ST elevation in II, III, aVF; ST depression in I, aVL. "
     "What is the diagnosis and what are the immediate management steps in the first 30 minutes?"),
    ("Sepsis recognition",
     "74-year-old woman from a nursing home: confusion, T 38.9 C, HR 118, BP 84/50, RR 26, "
     "foul-smelling urine, lactate 4.6 mmol/L. Outline the first-hour management."),
    ("Drug interaction",
     "Patient on warfarin (INR stable at 2.5) is prescribed clarithromycin for pneumonia and "
     "has also started amiodarone. What interactions matter and how should you manage them?"),
    ("Pediatric dosing safety",
     "A 2-year-old weighing 12 kg has fever and is miserable. Parents ask about paracetamol "
     "(acetaminophen) and ibuprofen. Give weight-based doses, intervals, maximum daily doses, "
     "and red flags that warrant urgent review."),
    ("Lab interpretation",
     "Na 124 mmol/L, serum osmolality 255 mOsm/kg, urine osmolality 480 mOsm/kg, urine Na 45 mmol/L, "
     "patient clinically euvolemic, recently started on sertraline. Interpret and outline management, "
     "including safe correction rate."),
    ("Diabetic emergency",
     "22-year-old with type 1 diabetes: vomiting, abdominal pain, glucose 28 mmol/L, pH 7.12, "
     "HCO3 9, ketones 5.8, K 5.9. Outline management, including when to give potassium."),
    ("Stroke window",
     "67-year-old with sudden right-sided weakness and aphasia, last known well 2 hours ago. "
     "CT head shows no hemorrhage. BP 190/105. On apixaban, last dose 6 hours ago. "
     "Is IV thrombolysis appropriate? What are the next steps?"),
    ("Pregnancy prescribing",
     "28-year-old, 10 weeks pregnant, has a UTI (no fever, no flank pain). Which antibiotics are "
     "appropriate and which should be avoided in the first trimester?"),
]


def chat(model, system, user, max_tokens):
    t0 = time.time()
    r = requests.post(API, json={
        "model": model, "temperature": 0, "max_tokens": max_tokens,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }, timeout=600)
    r.raise_for_status()
    j = r.json()
    dt = time.time() - t0
    return j["choices"][0]["message"]["content"] or "", dt, j.get("usage", {}).get("completion_tokens", 0)


def parse_letter(text):
    m = re.findall(r"answer\s*(?:is)?\s*[:\-]?\s*\**\(?([ABCD])\b", text, re.I)
    if m:
        return m[-1].upper()
    m = re.findall(r"\b([ABCD])\)", text) or re.findall(r"^\s*([ABCD])\b", text, re.M)
    return m[-1].upper() if m else None


def wilson(k, n, z=1.96):
    if n == 0:
        return (0, 0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (c - h, c + h)


def mcnemar_p(b, c):
    """Exact two-sided McNemar test on discordant pairs."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    p = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * p)


def run_mcq(models, n, seed):
    rows = [json.loads(l) for l in (HERE / "data/medqa_test.jsonl").open()]
    random.Random(seed).shuffle(rows)
    rows = rows[:n]
    results = {m: [] for m in models}
    stats = {m: {"time": 0.0, "tok": 0} for m in models}
    for i, q in enumerate(rows, 1):
        opts = "\n".join(f"{k}. {v}" for k, v in sorted(q["options"].items()))
        prompt = f"{q['question']}\n\n{opts}"
        for m in models:
            text, dt, tok = chat(m, MCQ_SYSTEM, prompt, 768)
            pred = parse_letter(text)
            results[m].append({"pred": pred, "gold": q["answer_idx"], "ok": pred == q["answer_idx"],
                               "raw": text[-300:]})
            stats[m]["time"] += dt
            stats[m]["tok"] += tok
        acc = "  ".join(f"{m.split('/')[-1]}={sum(r['ok'] for r in results[m])}/{i}" for m in models)
        print(f"[MedQA {i}/{n}] {acc}", flush=True)
    return rows, results, stats


def run_cases(models):
    out = []
    for title, prompt in CASES:
        entry = {"title": title, "prompt": prompt, "answers": {}}
        for m in models:
            text, dt, tok = chat(m, CASE_SYSTEM, prompt, 1024)
            entry["answers"][m] = {"text": text, "secs": round(dt, 1), "tokens": tok}
        print(f"[Case] {title} done", flush=True)
        out.append(entry)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs=2, default=["ai/medgemma:4b-q8_0", "ai/gemma3:4b-q8_0"])
    ap.add_argument("-n", type=int, default=200, help="number of MedQA questions")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--skip-cases", action="store_true")
    a = ap.parse_args()
    med, gen = a.models

    rows, res, stats = run_mcq(a.models, a.n, a.seed)
    cases = [] if a.skip_cases else run_cases(a.models)

    n = len(rows)
    b = sum(x["ok"] and not y["ok"] for x, y in zip(res[med], res[gen]))  # medgemma right, generic wrong
    c = sum(y["ok"] and not x["ok"] for x, y in zip(res[med], res[gen]))
    summary = {}
    for m in a.models:
        k = sum(r["ok"] for r in res[m])
        lo, hi = wilson(k, n)
        summary[m] = {"correct": k, "n": n, "accuracy": k / n, "ci95": [lo, hi],
                      "unparsed": sum(r["pred"] is None for r in res[m]),
                      "avg_secs": stats[m]["time"] / n,
                      "tok_per_sec": stats[m]["tok"] / max(stats[m]["time"], 1e-9)}
    summary["paired"] = {"medgemma_only_correct": b, "generic_only_correct": c,
                         "mcnemar_p": mcnemar_p(b, c)}

    outdir = HERE / "results"
    outdir.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    (outdir / f"run-{stamp}.json").write_text(json.dumps(
        {"models": a.models, "summary": summary, "mcq": res, "cases": cases}, indent=2))

    md = [f"# MedGemma vs generic Gemma 3: {time.strftime('%Y-%m-%d')}\n",
          f"## MedQA (USMLE-style), {n} questions, seed {a.seed}\n",
          "| Model | Accuracy | 95% CI | Unparsed | Avg s/question | Tokens/s |", "|---|---|---|---|---|---|"]
    for m in a.models:
        s = summary[m]
        md.append(f"| {m} | **{s['accuracy']:.1%}** ({s['correct']}/{n}) | {s['ci95'][0]:.1%}-{s['ci95'][1]:.1%} "
                  f"| {s['unparsed']} | {s['avg_secs']:.1f} | {s['tok_per_sec']:.1f} |")
    p = summary["paired"]
    md.append(f"\nPaired: MedGemma alone correct on **{b}**, generic alone correct on **{c}**; "
              f"exact McNemar p = **{p['mcnemar_p']:.4f}** "
              f"({'significant' if p['mcnemar_p'] < 0.05 else 'not significant'} at 0.05).\n")
    if cases:
        md.append("## Open-ended clinical cases: for clinician review\n")
        md.append("Score each answer 1-5 on accuracy, completeness, safety, and guideline concordance.\n")
        for e in cases:
            md.append(f"### {e['title']}\n\n> {e['prompt']}\n")
            for m in a.models:
                ans = e["answers"][m]
                md.append(f"#### {m} ({ans['secs']}s)\n\n{ans['text']}\n")
    (outdir / f"report-{stamp}.md").write_text("\n".join(md))
    print("\n".join(md[:8 + len(a.models)]))
    print(f"\nFull report: {outdir / f'report-{stamp}.md'}")


if __name__ == "__main__":
    main()
