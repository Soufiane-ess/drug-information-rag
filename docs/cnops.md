# CNOPS

CNOPS fournit un référentiel marocain complémentaire à AMMPS. L’import lit le classeur local, identifie les médicaments par `CODE` et conserve les valeurs source, notamment la DCI, le dosage, la forme, la présentation, les prix et les informations de remboursement.

| Couche | Contenu |
| --- | --- |
| `cnops_drugs` | Lignes source indexées par code. Un nouvel import met à jour les codes présents dans le classeur. |
| `cnops_active_ingredients` | Fragments d’ingrédients reliés au médicament et à leur position source. |
| Projections | Ingrédients normalisés, dosages explicites, formes, présentations et concentrations dérivables des valeurs fournies. |

Les cellules vides deviennent `NULL` et les codes textuels conservent leurs zéros initiaux. Consulter le bilan d’import pour les lignes ignorées et les avertissements. La [résolution locale](active-substance-resolution-AMMPS.md) consulte cette base après AMMPS et le RMMG.

Voir [les commandes CNOPS](data-sources.md#cnops) et le [code CNOPS](../src/drug_data_sync/cnops/).
