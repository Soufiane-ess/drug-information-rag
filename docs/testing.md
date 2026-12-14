# Testing

## Offline suite

```bash
python -m pip install -e .
python -m unittest discover -s tests -v
```

The suite uses standard-library unittest, HTTP mocks, temporary SQLite catalogs, synthetic HTML and generated test PDFs. Runtime dependencies are pinned in `requirements.txt`. Playwright's browser binary is an additional requirement for rendering tests.

## Fixture coverage

| Files under `tests/fixtures/` | Purpose and consumers |
| --- | --- |
| `ammps/*.html` | Synthetic commercially listed, withdrawn and generic records for the importer and CLI. |
| `bdpm_rcp_absence/*.html.gz` and manifest | Six synthetic descriptive-only or unavailable pages for the resolver and batch evidence tests. |
| `bdpm_rcp_indirect/*.html` | Synthetic imported-medicine links, generic links and reference-group pages for one-hop resolver tests. |
| `bdpm_rcp_normalization/standard.html` | Synthetic main, RCP and leaflet panels for ingestion, normalization and batch tests. |
| `bdpm_rcp_normalization/*.html.gz` and manifests | Six synthetic malformed-markup and heading variants with pinned hashes for normalization tests. |
| `rcp_validation/**/*.json` | Trimmed hash inventories, numeric expected results and bounding boxes for frozen EMA regressions. The JSON contains no source PDF pages. |

## Dataset integration tests

- Follow [Data Sources](data-sources.md) to put the CNOPS workbook and BDPM composition file at their expected paths. The original workbook test and the `BdpmRealStructureTests` class run when their files are present. Newer BDPM releases can change the cases used by historical assertions.
- For frozen EMA tests, use the medicine finder or official BDPM document links to obtain French originals and compare their SHA-256 digests with `tests/fixtures/rcp_validation/medis29/sample.json`. To replay the catalog-based checks, provide the matching frozen SQLite catalog at `ingested_data/medis22/full/catalog.sqlite`, including provenance and CIS associations. The live acquisition procedure in [Data Sources](data-sources.md) can build a new catalog, but cannot guarantee the original bytes or metadata. Historical catalog and PDF versions may require access to an authorized archive.
- Individual EMA PDF regressions specify their local `reference.pdf` paths in `tests/test_ema_sections.py`, `tests/test_ema_residuals.py`, `tests/test_ema_capture_policies.py` and `tests/test_ema_robustness.py`. Place authorized matching originals at those paths to replay them. Current EMA PDFs may have different layout and pagination. Tests skip when their historical inputs are missing.

## Chromium tests

GitHub Actions installs Chromium Headless Shell and its Linux dependencies through the pinned Playwright package. On pushes to `main` and pull requests, CI sets `MEDIS28_BROWSER_TESTS=1` for one discovery run that includes all nine browser regressions. Local discovery skips these tests by default.

To reproduce CI on Ubuntu after installing the project, run:

```bash
python -m playwright install --with-deps --only-shell chromium
MEDIS28_BROWSER_TESTS=1 python -m unittest discover -s tests -v
```

For a focused browser run after installation, use:

```bash
MEDIS28_BROWSER_TESTS=1 python -m unittest tests.test_bdpm_rcp_html_render -v
```

## Live LLM demo

Set `OPENROUTER_API_KEY` and run `python -m main` for a live parsing request. This credentialed demo runs independently of the test suite and CI.
