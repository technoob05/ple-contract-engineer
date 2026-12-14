# contract-engineer: a contract-checked harness for Physical-Engineering's Last Exam

An agent harness for the [PLE competition](https://www.kaggle.com/competitions/physical-engineerings-last-exam).
It runs on `google-cloud/gpt-oss-120b` (see `submission.yaml`).

## Idea in one paragraph

On PLE most lost points are not wrong engineering but broken contracts: a deliverable that is missing, sits at the
wrong path, or fails a hard format gate (the PLE paper reports that a quarter of zero-score runs have no gradable
deliverable, and that items meeting 91% of their constraints still lose objective credit). So the harness lets code,
not the model, decide when the work is done. The tool loop is the reference `custom-openai` engine from the official
kit (`engine.py`, Apache-2.0, three small hooks added); `harness.py` adds four mechanisms, each behind a switch so it
can be ablated:

| switch | what it does |
|---|---|
| `PLE_PREFLIGHT` | the harness inventories the workspace (files, sizes, tools, Python modules) before the first model turn |
| `PLE_GATE` | finds every deliverable the task names (absolute, relative, bare names, members of `submission.zip`, files that must be updated), and before accepting an answer checks that each exists, is non-empty and parses (zip, xlsx, docx, json, py, pdf, dxf, and IFC products that lack geometry) |
| `PLE_AUDIT` | one audit round: quote every requirement, show evidence from the files, and write an executable `check_constraints.py` with one assert per hard constraint |
| `PLE_CLOSING` | the final message lists every file produced, for the rubric judge |
| `PLE_RESAMPLE` (default 6) | an empty turn (no text, no tool call) is asked again with the same context instead of a "continue" nudge; on the Kaggle proxy gpt-oss often calls its builtin `container.exec`, which the server drops |

`PLE_PROMPT` switches the engineer-of-record system prompt; `PLE_MAX_MINUTES` caps a task's time (300 in
`submission.yaml`, so dev runs fit in a CI job).

## Files

| file | role |
|---|---|
| `submission.yaml` | model, install and serve commands, settings |
| `serve.py` | WebSocket entry point |
| `harness.py` | the four mechanisms above |
| `engine.py`, `taskbridge.py` | reference tool loop and protocol bridge from `google-research/ple` (Apache-2.0) |
| `artifacts/` | dev-set outputs from `eval/run.py` |
| `tools/` | dev-only: a model proxy relay and the CI workflow inputs (not used at evaluation time) |

## Reproduce

```bash
git clone https://github.com/google-research/ple && cd ple
uv tool install harbor==0.20.0 --with websockets
# MODEL_PROXY_URL / MODEL_PROXY_KEY: kit/model_proxy (Vertex AI) or any proxy serving the google-cloud names
DOCKER_DEFAULT_PLATFORM=linux/amd64 uv run python eval/run.py ../contract-engineer --env-file local.env
```

Dev runs for this repository used `.github/workflows/dev-eval.yml` (one GitHub Actions job per task), with the model
served through `tools/kaggle_proxy_relay.py`. Judge model for local dev scores: see the Writeup.

## License

Apache-2.0 (`LICENSE`). `engine.py` and `taskbridge.py` are Copyright 2026 Google LLC, Apache-2.0.
