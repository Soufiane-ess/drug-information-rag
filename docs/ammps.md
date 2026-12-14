# AMMPS

AMMPS fournit le référentiel marocain principal, le répertoire des groupes génériques (RMMG) et les médicaments retirés. L’acquisition conserve les octets HTML et un manifeste par instantané. L’import lit un instantané local complet et conserve les valeurs source et leur provenance dans SQLite.

| Étape | Résultat |
| --- | --- |
| Acquisition | Pages HTML, empreintes et manifeste. Une reprise complète les pages manquantes de l’instantané. |
| Import | Médicaments, groupes et spécialités génériques, retraits et provenance par instantané. |
| Normalisation | Ingrédients par position, dosages explicites, formes et présentations. Les cas incertains gardent leur statut. |
| RMMG | Liens commerciaux déterministes lorsque l’identité et l’EPI concordent. Les substances explicites des groupes sont aussi structurées. |

Le statut de retrait est conservé indépendamment du résultat de résolution. Voir [les commandes AMMPS](data-sources.md#ammps) et le [code AMMPS](../src/drug_data_sync/ammps/).
