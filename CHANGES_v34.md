# Ghumi Ghumi v34: LLM evals, and the fixes they found

## 1. Home page (approved design)

- The trip form sits next to the hero text again, like the design you picked.
  In v33 the Reel box was a third item in a two-column grid, and that pushed
  the form underneath the text.
- Below the form: **"Have an Instagram Reel? 📸 Plan from the Reel instead"**.
  It swaps the form card for the Reel reader. "← Back to the form" swaps it back.
  Using a Reel fills in the form (city, days, "Must visit ..." notes) and
  switches back to the form automatically.
- A thin strip at the top says it is a demo project: no real bookings are
  made, and payments run in Razorpay test mode only. This is true because
  `config.py` refuses any key that is not `rzp_test_`.

## 2. What LLM evals the project had before v34

None. There were three evaluation scripts:

- `eval_recommendations.py` checks place ranking.
- `eval_agent.py` is the 50-trip scorecard.
- `rag/eval_retrieval.py` compares TF-IDF and BM25.

All three run **with the model switched off**. They measured the Python
parts. Nothing measured what the model itself writes or understands. The
only check on model output was one guard on the itinerary text: no prices,
and at least half the stops mentioned.

## 3. What v34 adds

`backend/evals/run_llm_evals.py` scores the five jobs the model does. Each
job has a hand-labelled test set in `backend/evals/datasets/`.

| Job | Test set | Scores |
|---|---|---|
| Chat edits → changes | 49 messages: easy, hard, "not an edit", hold-out | precision, recall, F1, exact match |
| Trip notes → preferences | 31 notes | case accuracy, field accuracy, false alarms |
| Reel caption → city and places | 17 captions (emojis, hashtags, Hinglish) | city accuracy, place F1, invented-place rate |
| Fixed plan → day text | 6 plans, 18 days | pass rate, invented places, prices, weather talk, coverage, order kept |
| English → Hindi | 20 real app sentences | numbers, times, Rs and `{placeholders}` kept; right script; sensible length |

**Raw and shipped.** Every score is measured twice:

- **raw** is what the model answered.
- **shipped** is what the traveller sees after the app's guards.

The gap between the two is what the guards are worth.

**One set of rules, used twice.** The checks live in `backend/llm_checks.py`.
The live app runs them on every answer as guardrails, and the evals use the
same functions as scorers. So an eval number means exactly what happens on
the site.

**Three modes:**

- `--mode rules` uses no model. It scores the plain-rules fallback that every
  user gets when Groq is down or rate-limited.
- `--mode fake` uses a scripted model that makes planted mistakes: it invents
  a place, mentions a price, gets a number off by one, reads in a diet nobody
  asked for, changes a number in a translation, or leaves a translation in
  English. This proves the scorers and guards catch those mistakes. It is
  fully repeatable, so it runs in CI.
- `--mode live` uses the real model on Groq. Add `--judge` to have a model
  grade the writing from 1 to 5 against a written rubric: faithful, useful,
  clear, tone. Set `JUDGE_MODEL` to a different model, because a model rates
  its own writing too kindly. The report says so when you don't.

**Hold-out cases.** Some cases were written *before* any fix and never used
to tune the fixes. They show whether a fix generalises or only memorises the
test set.

**Regression gate.** `--check-baseline` compares against `evals/baseline.json`.
GitHub Actions (`.github/workflows/llm-evals.yml`) runs the rules and fake
modes on every push. The live mode runs only when started by hand, and only
if the repo has a `GROQ_API_KEY` secret.

## 4. What the evals found, and what was fixed

### Plain rules: what users get when the model is down

| Score | Before | After |
|---|---|---|
| Chat edits, exact match | 0.51 | **0.98** |
| Chat edits, hard phrasings | 0.21 | **0.93** |
| Chat edits, hold-out | 0.07 | **1.00** |
| Notes, case accuracy | 0.58 | **0.94** |
| Notes, hold-out | 0.00 | **0.67** |
| Notes, false alarms | 0.065 | **0.032** |
| Reel, place F1 | 0.82 | **0.92** |
| Reel, hold-out place F1 | 0.67 | 0.67 (unchanged) |

- **Chat edits** (`agent/editor.py`) now understand:
  - nights ("stretch it to 4 nights" means a 5-day trip; "two more nights");
  - "one day shorter";
  - "we can only spend 30,000" and "say 50 thousand total";
  - "so 4 of us";
  - "switch the first and second day";
  - "day 2 looks exhausting";
  - "I'd rather not see X" and "not keen on X";
  - "add Nahargarh Fort", which becomes a must-visit;
  - "less walking".

  An amount under Rs 1,000 is never taken as a trip budget.
- **Notes reader** (`preferences.py`):
  - **Bug fixed:** "don't miss the temples" used to *remove every temple*. The
    word "don't" was read as "skip". The new false-alarm test cases exposed it.
  - It now understands:
    - "religious places aren't really our thing";
    - "I don't do well with heights";
    - "keep afternoons light";
    - "shakahari";
    - "we'd love to catch the aarti at Dashashwamedh Ghat".
- **Reel reader** (`inspire.py`) now reads names it used to miss:
  - names ending in Jhula, Ashram, Gali, Drive, Pagoda, Estate, Town or La;
  - names where the place word comes first ("Lake Pichola", "Gateway of India").

  The hold-out score did not move: "Memorial", "Border", "Seat" and "Camp"
  are still unknown to the rules. Plain rules cannot know every place word,
  and this is the job the model is for.

### With a model that makes mistakes (fake mode)

| Score | Before | After |
|---|---|---|
| Chat edits, exact match | 0.86 | **0.98** |
| Notes, case accuracy | 0.61 | **0.97** |
| Notes, false alarms | 0.26 | **0.03** |
| Reel, place F1 | 0.965 | **0.983** |
| Itinerary days showing the model's own writing | 0.39 | **0.78** |
| Itinerary days that pass every check (shipped) | 1.00 | 1.00 |

- **The model's numbers are checked against the rules** (`editor.reconcile`).
  The rules only fire when a number is written in the message, so when both
  found the same kind of change, the rules' number is used. Without this,
  "budget 40k" became Rs 40,001. If the model forgot half of a two-part
  request, the missing half is added back.
- **The model can't make up preferences** (`preferences.ground`). A diet is
  only accepted when the notes talk about food. A must-visit place is only
  accepted when its name is in the notes.
- **Reel places are merged.** The model's list is kept, and any place the
  rules spotted that the model dropped is added back. Invented places were
  already filtered out.
- **Bad sentences are repaired, not whole paragraphs thrown away**
  (`llm_checks.repair_paragraph`, `loop.check_paragraph`). Before, one bad
  sentence ("Entry is about Rs 500") replaced the whole day's text with the
  plain template. Now only that sentence is removed. The template is used
  only if what is left still fails, for example because it covers less than
  half the stops. Weather talk on a dry day is removed the same way.
- **New guard: invented places in the itinerary text.** The prompt always
  said "never invent a place"; now it is enforced. Spelling variants are
  allowed, so "Amber Fort" for "Amer Fort" is fine.
- **New guard: translations.** A Hindi translation is shown only if:
  - numbers, times, Rs amounts and `{placeholders}` are unchanged;
  - it is really in Devanagari;
  - its length is sensible.

  Otherwise that line stays in English, which is never wrong.

## 5. Running it

From the `backend` folder:

```powershell
python evals/run_llm_evals.py --mode rules
python evals/run_llm_evals.py --mode fake --judge
python evals/run_llm_evals.py --mode live --judge --out evals/reports/live.json
```

These numbers came from rules mode and fake mode only. The real model's
numbers need your Groq key: run `--mode live`. Then save them as the live
baseline with `--update-baseline`, so later prompt or model changes can be
compared against them.

## 6. Other changes

- `loop.build_itinerary_prompt()`: the itinerary prompt is built in one
  place, so the eval sends the model exactly what the live app sends.
- `llm.ask_json(..., model=...)` and the `JUDGE_MODEL` setting are used for
  the judge.
- Tests: `tests/test_v34_llm_evals.py` (+29). The backend now has 439 tests,
  all passing. The frontend tests and build pass.
