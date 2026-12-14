"""Project one local EMA PDF into a draft with captures and diagnostics."""
import argparse
import hashlib
import json
from pathlib import Path

from drug_data_sync.bdpm.rcp_ema_sections import review_from_dict, project_ema_pdf
from drug_data_sync.bdpm.rcp_section_workflow import atomic_write, json_bytes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', type=Path, required=True)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--review', type=Path, help='Optional RAW-scoped table and figure zones JSON')
    args = parser.parse_args()
    review = None
    if args.review:
        data = json.loads(args.review.read_text())
        review = review_from_dict(data)
    # Unique workspace, including on failure. Never replace an earlier draft.
    args.output.mkdir(parents=True, exist_ok=False)
    result = project_ema_pdf(args.catalog, args.sha256, args.output/'images', review=review)
    payloads = {'extraction.json': [d.model_dump() for d in result.documents],
                'anomalies.json': result.diagnostics, 'captures.json': result.captures}
    hashes = {}
    for name, value in payloads.items():
        content = json_bytes(value)
        atomic_write(args.output/name, content, immutable=True)
        hashes[name] = hashlib.sha256(content).hexdigest()
    manifest = result.manifest | {'file_sha256': hashes, 'image_sha256': result.image_sha256}
    atomic_write(args.output/'manifest.json', json_bytes(manifest), immutable=True)


if __name__ == '__main__':
    main()
