# Drug Information RAG

[![Offline tests](https://github.com/Soufiane-ess/drug-information-rag/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Soufiane-ess/drug-information-rag/actions/workflows/ci.yml)

## Project Overview

Drug Information RAG is an actively developed application commissioned by healthcare professionals. It links medicine names used in Morocco to active substances and prepares regulatory product information for a future retrieval and synthesis workflow. Clinical use will follow specialist validation.

## Business Problem

A Moroccan trade name may map to several products, while the relevant Summary of Product Characteristics (SmPC, or RCP in French) may be published under a different name in France or by the European Medicines Agency. The application resolves the active substance or combination first and preserves withdrawal status, source provenance and distinctions that can affect clinical interpretation.

## Key Results

The development corpus recorded the following totals after the initial extraction batch and targeted reruns.

| Source | Distinct original documents | Technically validated records |
| --- | ---: | ---: |
| BDPM HTML | 13,027 | 13,278 |
| EMA PDF | 1,116 | 2,353 |
| **Total** | **14,143** | **15,631** |

A source document is counted once by its original content hash. A pharmaceutical record pairs an original document with a French medicine identifier (CIS). One shared EMA PDF can support several CIS records. Technical validation checks extraction and data integrity. Medical validation requires a separate specialist review.

## Architecture

Batch jobs import medicine data into SQLite, acquire French and European RCP documents, and extract their content from stored originals. The repository provides local active-substance resolution and a separate LLM question-parsing demo. See the [implemented and target architectures](docs/architecture.md).

## Data Sources

| Source | Role |
| --- | --- |
| AMMPS | Moroccan medicine dictionary, generic groups and withdrawals |
| CNOPS | Complementary Moroccan reference with ingredients, presentations and reimbursement data |
| BDPM | French specialty and composition catalog and HTML RCPs |
| EMA | French-language PDFs linked from eligible BDPM records |

See [dataset formats, acquisition and attribution](docs/data-sources.md).

## Engineering Challenges

- Normalize ingredients, strengths, forms and presentations across HTML listings, Excel workbooks and tab-delimited catalogs while retaining original fields.
- Resolve active-substance combinations, surface conflicting evidence and keep presentation-level differences available for question-specific retrieval.
- Extract structured HTML and PDF sections while handling malformed markup, split headings and tables that require rendered captures.
- Process shared source documents once while preserving each CIS association. Resume interrupted batches from compatible checkpoints and retry transient failures.

## LLM Integration

The OpenRouter Python SDK drives a standalone French-language question-parsing demo. Pydantic validates its structured output, and OpenTelemetry records the parsing operation. The demo sends its example prompt to OpenRouter and exports spans to a local OTLP endpoint at `http://localhost:6006/v1/traces`. Use synthetic questions for demonstrations.

## Reliability and Data Quality

Acquisition preserves original bytes, hashes, source URLs and historical associations. Technical gates record incomplete or unsupported extraction cases. Offline regression tests exercise normalization, provenance, retries, validation and source-specific parsing.

## Technology Stack

Python 3.11 or newer, SQLite, HTTPX, openpyxl, Beautiful Soup with html5lib, PyMuPDF, Pillow, Playwright, Pydantic, OpenRouter, OpenTelemetry and unittest.

## Getting Started

From the repository root on Linux or macOS with Python 3.11 or newer:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m unittest discover -s tests -v
```

For data workflows, follow [Data Sources](docs/data-sources.md). The optional LLM demo reads `OPENROUTER_API_KEY` from the environment or a local `.env` copied from `.env.example`.

## Usage Examples

### Resolve a Moroccan medicine

Populate the local catalogs first. Include `--snapshot "<id>"` to pin the AMMPS snapshot.

```bash
python -m active_substance_resolution ELOXATINE \
  --ammps-db ingested_data/ammps_drugs.sqlite \
  --cnops-db ingested_data/cnops_drugs.sqlite
```

### Extract RCP HTML and PDF

Run this after the BDPM acquisition batch. Reuse the same output directory to resume a compatible interrupted run.

```bash
python -m playwright install chromium
python -m scripts.extract_rcp --output ingested_data/rcp/extraction-corpus \
  batch --catalog ingested_data/bdpm.sqlite --source all --workers 3 --captures 1 \
  --timeout 600 --max-attempts 3 --retry-transient
```

Use `--source html` or `--source ema` and separate output directories for individual formats. The timeout and retry options apply to EMA extraction.

### Parse a sample question

```bash
python -m main
```

## Testing

The default suite uses synthetic inputs and mocked providers. GitHub Actions runs the suite with all nine Chromium rendering regressions enabled, using Playwright-managed Chromium Headless Shell. CI requires no credentials or private datasets. See [testing](docs/testing.md) for optional external dataset checks, Chromium regressions and the live LLM demo.

## Project Status and Roadmap

Catalog ingestion, active-substance resolution, local RCP acquisition and extraction, technical validation and question parsing are implemented as separate workflows. Planned work includes specialist fidelity review, chunking, embeddings, vector indexing, question-driven retrieval, grounded generation with citations and end-to-end evaluation.

## Limitations

Data coverage depends on the available source snapshots. Missing local RCP documents require a separate acquisition batch. Historical corpus totals describe a recorded batch and targeted reruns; a fresh download can produce different counts. The current question-parsing demo ends at structured output.

## Medical Disclaimer

This development software is intended to support professional information retrieval after specialist validation. Verify pharmaceutical information against the applicable official references and use independent professional judgment. Clinical deployment requires specialist validation.
