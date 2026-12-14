# Extraction des RCP HTML BDPM

Le pipeline lit le contenu de l’onglet RCP dans le HTML archivé. Le JSON conserve les rubriques dans l’ordre du document et représente leur contenu en blocs de texte, titres internes et captures de tableaux.

| Règle | Traitement |
| --- | --- |
| Rubriques | Utiliser la classe `AmmAnnexeTitreN` au niveau attendu. Pour `AmmCorpsTexte`, reconnaître la rubrique si le numéro, l’intitulé et l’ancre de sommaire concordent. Le contenu avant la rubrique 1 devient le préambule. |
| Images source | Écarter les images dans et hors des tableaux, et conserver le texte adjacent. |
| Tableaux | Capturer le tableau dans Chromium hors ligne. Ignorer les `span` vides sans enfant au cadrage. Si du texte dépasse de la page, décaler le rendu puis revérifier le cadre. |
| Rubrique 4.8 | Regrouper les effets par catégorie quand leur fréquence est explicite. Pour un tableau ambigu, garder la capture lisible et signaler le repli. |

Les captures manquantes, les rubriques obligatoires absentes et les échecs d’intégrité restent bloquants. Les corrections manuelles passent par une revalidation technique avant publication. Le workflow conserve les versions et les empreintes des fichiers.

## Étapes d’extraction

```mermaid
flowchart TD
  A["Lire le RAW local et vérifier son SHA-256"] --> B["Identifier l’onglet RCP"]
  B --> C["Parcourir le HTML dans l’ordre du document et écarter les images source"]
  C --> D["Rattacher le préambule, les titres et le texte aux rubriques"]
  D --> E{"Tableau à traiter ?"}
  E -->|Non| H
  E -->|Oui| F{"Rubrique 4.8 avec associations explicites ?"}
  F -->|Oui| G["Ajouter les effets et fréquences en texte par catégorie"]
  F -->|Non| P["Cadrer et capturer le tableau en PNG avec Chromium hors ligne"]
  G --> H
  P --> H["Contrôler la structure, la couverture du texte et l’intégrité des PNG"]
  H --> I{"Anomalie bloquante ?"}
  I -->|Non| J["Publier le JSON techniquement validé"]
  I -->|Oui| K["Enregistrer le JSON extrait et les diagnostics"]
  K -->|Correction manuelle déposée| H
```

Voir [la commande d’extraction](../README.md#extract-rcp-html-and-pdf) et le code de [structuration](../src/drug_data_sync/bdpm/rcp_sections.py) et de [capture](../src/drug_data_sync/bdpm/rcp_html_render.py).
