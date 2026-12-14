# Résolution des substances actives

Le résolveur consulte les bases locales en lecture seule. Il cherche successivement dans les médicaments AMMPS, les groupes RMMG, CNOPS, puis les médicaments retirés AMMPS. Il utilise par défaut le dernier instantané AMMPS. La comparaison normalise la casse, les accents et l’espacement. Un nom peut aussi être reconnu avant un dosage explicite.

| Résultat | Signification |
| --- | --- |
| `RESOLVED` | Les candidats convergent vers un ensemble de substances actives. |
| `AMBIGUOUS` | Les candidats fournissent des identités incompatibles ou insuffisantes. |
| `UNRESOLVED` | Les sources locales ne fournissent pas d’identité exploitable. |

Le résultat conserve les candidats, leurs identifiants source et la version consultée. Le statut de retrait est propagé indépendamment du résultat. Une fois l’identité pharmacologique établie, plusieurs RCP peuvent être pertinents selon la question.

Voir [la commande de résolution](../README.md#resolve-a-moroccan-medicine) et le [code du résolveur](../src/active_substance_resolution/).
