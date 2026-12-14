# Catalogue BDPM et acquisition des RCP

`CIS` et `CIS_COMPO` sont importés dans le même instantané SQLite. La normalisation projette les compositions comparables tout en conservant les champs RAW. La recherche d’une substance renvoie les CIS compatibles.

L’acquisition est un traitement batch. Le résolveur utilise l’onglet RCP de la fiche BDPM, puis l’HTML qu’il contient ou le lien direct vers le PDF EMA. Le groupe générique constitue un repli uniquement lorsque l’identifiant de l’onglet RCP est absent. Une erreur de téléchargement alors que le lien existe reste un incident d’acquisition à examiner.

Le catalogue conserve les octets immuables par SHA‑256, les acquisitions, leurs URL et leur instantané, ainsi que les associations CIS. Une nouvelle version reste distincte des précédentes. Les extractions lisent ce catalogue local. Les téléchargements restent réservés au traitement batch.

Voir [les commandes BDPM](data-sources.md#bdpm), le [code du catalogue](../src/drug_data_sync/bdpm/rcp_catalog.py) et celui du [résolveur de références](../src/drug_data_sync/bdpm/rcp_resolver.py).
