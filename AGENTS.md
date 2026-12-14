# Engineering guidance

This actively developed application addresses a healthcare information need in Morocco. Treat all outputs as development artifacts pending specialist validation.

- Resolve medicine names to active substances or combinations using trusted local AMMPS and CNOPS data. Use commercial presentation details when they materially affect the question.
- Preserve withdrawal status throughout resolution, retrieval and presentation. Display it prominently when known. Report a withdrawal reason only when a source provides it.
- Allow multiple relevant RCPs and preserve meaningful differences by strength, form, route, jurisdiction or population. Ask for clarification when ambiguity prevents a reliable answer. Never average conflicting recommendations or extrapolate beyond sources.
- Keep reference discovery and RCP acquisition in offline batch commands. Runtime retrieval reads pre-ingested local documents. Preserve immutable original bytes, hashes, provenance, historical versions and every CIS association.
- Keep extraction validation and specialist review distinct. Preserve structured diagnostics for missing, ambiguous or blocked inputs and test changes with offline regressions.
- Preserve Python package names and the `src/` layout. Install with `python -m pip install -e .` and run commands and tests from the root. Keep direct dependencies in `requirements.txt`.
- Use synthetic fixtures for default tests. Keep credentials, raw datasets, generated databases, captures and reports local. Document optional browser and external-data dependencies.
