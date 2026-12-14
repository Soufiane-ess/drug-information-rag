# Data sources

Run imports from the repository root. Store local inputs under `raw_data/` and SQLite catalogs under `ingested_data/`.

## AMMPS

The Moroccan Agency for Medicines and Health Products publishes the [medicine list](https://www.ammps.gov.ma/basesdedonnes/liste_marocaine_des_medicaments), [generic directory](https://ammps.gov.ma/repertoire-medicaments-generiques) and [withdrawn medicines](https://www.ammps.gov.ma/basesdedonnes/medicaments-retires). The downloader builds an HTML snapshot with a manifest and separate `medicines/`, `generics/` and `withdrawn/` subdirectories.

```bash
python -m drug_data_sync.ammps download
python -m drug_data_sync.ammps import "<snapshot-directory>" ingested_data/ammps_drugs.sqlite
python -m drug_data_sync.ammps normalize-ingredients ingested_data/ammps_drugs.sqlite --snapshot "<id>"
python -m drug_data_sync.ammps normalize-forms-presentations ingested_data/ammps_drugs.sqlite --snapshot "<id>"
python -m drug_data_sync.ammps link-generics ingested_data/ammps_drugs.sqlite --snapshot "<id>"
python -m drug_data_sync.ammps normalize-generic-groups ingested_data/ammps_drugs.sqlite --snapshot "<id>"
```

The downloader prints a path under `raw_data/ammps/snapshots/`. Pass that path to the importer and use the ID from the import for subsequent steps. Resume with `python -m drug_data_sync.ammps download --resume "<snapshot-directory>"`. Record AMMPS and the snapshot date as provenance. Redistribution terms for captured HTML were not verified, so keep originals local.

## CNOPS

Download the XLSX from the [official CNOPS resource](https://data.gov.ma/data/fr/dataset/2cdfd9f4-289d-4e9a-8998-50bd03f8e874/resource/094733f5-5434-4163-b837-df0e7b665127). The importer expects the workbook and its medicine-code column, including text codes with leading zeros.

```bash
mkdir -p raw_data/cnops
# Save the official workbook as raw_data/cnops/ref-des-medicaments-cnops-2014.xlsx.
python -m drug_data_sync.cnops import \
  raw_data/cnops/ref-des-medicaments-cnops-2014.xlsx ingested_data/cnops_drugs.sqlite
```

The [dataset listing](https://data.gov.ma/data/fr/dataset/referentiel-des-medicaments) identifies CNOPS as producer and lists the Open Database License (ODbL). Credit CNOPS and review the linked terms before redistribution. Treat this workbook as a historical reference.

## BDPM

Download the specialty and composition files from the same release of the [BDPM download page](https://base-donnees-publique.medicaments.gouv.fr/telechargement). Both are headerless tab-delimited text. Keep their original encoding and filenames. The download page requires source and update-date attribution and preservation of the data and its meaning.

```bash
mkdir -p raw_data/bdpm
# Save CIS_COMPO_bdpm.txt and CIS_bdpm.txt from the official download page.
python -m drug_data_sync.bdpm import raw_data/bdpm/CIS_COMPO_bdpm.txt ingested_data/bdpm.sqlite
python -m drug_data_sync.bdpm import-cis raw_data/bdpm/CIS_bdpm.txt ingested_data/bdpm.sqlite --snapshot "<id>"
python -m drug_data_sync.bdpm normalize ingested_data/bdpm.sqlite --snapshot "<id>"
python -m drug_data_sync.bdpm ingest-rcp ingested_data/bdpm.sqlite --snapshot "<id>" --limit 50
```

Use the snapshot ID from the first import. Remove `--limit 50` for the full batch, use `--cis <CIS>` to target records or `--missing-only` to reuse validated acquisitions. The batch resolves official links and preserves original HTML and PDF in the local catalog.

## EMA

The BDPM batch follows qualifying links to French-language EMA product-information PDFs. Individual products can also be inspected through the [EMA medicines finder](https://www.ema.europa.eu/en/medicines). Preserve the document hash and origin. Consult the [EMA legal notice](https://www.ema.europa.eu/en/about-us/about-website/legal-notice) and document-specific rights before reuse. This repository distributes neither the original PDFs nor extracted pharmaceutical text.
