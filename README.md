# Campaign Budget Allocation Agent

This repository contains the Python solution and evaluator source for the December 2026 HackerRank Orchestrate campaign allocation challenge.

The agent processes the challenge-provided campaign requests and SQLite evidence, applies each request's `as_of` cutoff and campaign constraints, and writes campaign allocations to `output.csv`. For proposed tests, it can price applicable signed placement quotes and estimate report feasibility from sample capacity and delivery/review terms. The evaluator checks the generated output against the supplied case data.

## Run

The challenge dataset and creative assets are not included. Place the authorized challenge `dataset/` directory at the repository root, then run:

```powershell
python code/main.py
python code/evaluation/main.py
```

The implementation uses only the Python standard library. The evaluation script expects the generated `output.csv` at the repository root.

## Files

- `code/main.py` — deterministic allocation generator
- `code/evaluation/main.py` — output and decision evaluator
- `code/requirements.txt` — dependency declaration

Scored requests, campaign databases, creative media, generated outputs, and session traces are intentionally not included.
