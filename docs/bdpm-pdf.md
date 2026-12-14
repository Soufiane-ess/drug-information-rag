# Extraction PDF EMA — règles fonctionnelles

Le traitement lit les PDF acquis localement, vérifie leur empreinte et conserve les RAW. Les pages citées illustrent les règles appliquées à l’ensemble du corpus.

| Zone | Traitement | Exemple |
| --- | --- | --- |
| Figures, graphiques et légendes | Exclure les illustrations, les libellés, les légendes et les consignes qui leur sont rattachées. Conserver les paragraphes autonomes. | Kayfanda p. 11, légende du graphique ; Norvir p. 94, ponctuation isolée dans la figure |
| Encadrés d’avertissement et panneaux illustrés | Exclure le dessin et le texte du panneau. Des séparateurs verticaux et des illustrations réparties entre les colonnes permettent de retrouver les panneaux ouverts et leurs continuations. Une structure tabulaire illustrée suit la règle des figures. | Trisenox p. 28 ; Onbrez Breezhaler p. 15 ; Seebri Breezhaler p. 42 |
| Tableaux | Capturer en PNG, y compris en 4.8. Pour un tableau titré dont le cadre complet est établi, capturer du titre jusqu’aux dernières notes associées dans un seul PNG. Les cellules couvertes sortent du texte et du contrôle d’ordre. | Onglyza p. 14 ; Zykadia p. 20 et 48 ; Bortezomib Accord p. 5, 8 et 33 |
| Formules bidimensionnelles | Conserver en PNG les termes dans leur disposition source. | Pregabalin Zentiva p. 5 |
| Caractères parasites | Écarter les lettres isolées, les séquences répétitives parasites et les tirets surdimensionnés qui se superposent à plusieurs lignes. Conserver les mots et les signes intégrés au texte. | Zalasta p. 61 ; Febuxostat Viatris p. 50 |
| Pagination et contacts | Écarter les numéros isolés en marge basse. Lorsque le numéro correspond à la page et s’aligne sur les pieds de page voisins, tolérer un léger chevauchement avec le paragraphe au-dessus. Soustraire les contacts administratifs au contrôle d’ordre et conserver leur texte. | Cabometyx p. 23 ; Tevagrastim p. 54 |
| Médicament non autorisé | Préserver le statut et les paragraphes sans conflit. Écarter les tableaux, formules, figures et fragments ambigus avec une trace non bloquante. | Alofisel p. 17–20 |

Les tableaux sont repérés par leurs grilles, leurs colonnes ou leurs zones revues. Les traits qui suivent le contour du texte sont traités comme des soulignements. Pour les tableaux titrés, `Tableau N` est reconnu avec ou sans ponctuation. Les bordures segmentées sont raccordées, les renvois dans les cellules restent dans leur tableau et les repères séparés aident à rattacher les notes. Si le cadre complet ne peut pas être établi, les détecteurs existants peuvent encore produire des zones candidates. Les diagnostics tabulaires restent non bloquants et, en cas d’échec de capture, le texte extractible est conservé.

## Enchaînement implémenté

```mermaid
flowchart TD
  A["Lire le RAW local et vérifier son SHA-256"] --> B["Nettoyer les parasites, qualifier les contextes et relever le statut"]
  B --> C["Repérer les pieds de page et préidentifier les rubriques RCP"]
  C --> D{"Médicament non autorisé ?"}
  D -->|Oui| E["Garder les paragraphes sans conflit et préserver le statut"]
  E --> M
  D -->|Non| F["Repérer les figures et panneaux, puis détecter les tableaux candidats"]
  F --> G["Exclure les figures et structures illustrées, ajouter les formules 2D"]
  G --> H["Délimiter les tableaux et leurs notes, puis vérifier les PNG"]
  H --> I["Ancrer les PNG valides, retirer les cellules couvertes et conserver le texte en cas d'échec"]
  I --> J["Écarter la pagination et contrôler l'ordre du texte restant"]
  J --> K{"Retour vertical ?"}
  K -->|Non| M
  K -->|Oui| L["Écarter les fragments ambigus associés à une zone graphique, puis revérifier l'ordre"]
  L --> N{"Un retour subsiste ?"}
  N -->|Non| M
  N -->|Oui| O["Essayer sort=True sur une page textuelle simple, sinon tenter un PNG de repli"]
  O --> M["Réémettre les titres et rattacher le contenu aux rubriques et aux CIS"]
  M --> P["Vérifier la structure, la provenance et l'intégrité, puis publier si les contrôles passent"]
```

- **Rubriques et frontières** — Le pipeline réassemble les titres fragmentés, accepte les équivalences et les coquilles prévues et conserve le titre source. Les rattrapages de numéro ou d’intitulé exigent un contexte suffisamment clair. Une mention intégrée à une phrase ne crée pas de frontière RCP, notice ou annexe. Un renvoi externe reconnu conserve le contexte courant.
- **Captures** — Le journal distingue le périmètre tabulaire du cadre du PNG. Un titre couvert par l’image reste une rubrique dans le JSON. Les fragments voisins hors périmètre tabulaire restent dans le texte.
- **Ordre natif** — La lecture commence avec `sort=False`. Après un retour vertical, la zone d’examen autour d’une figure s’étend de 2 cm au-dessus et au-dessous, sur la même largeur. Seuls les fragments ambigus impliqués dans le retour sont écartés à cette étape. Sur une page textuelle simple, `sort=True` remet les fragments dans l’ordre visuel si leur correspondance avec le texte source est vérifiable. Les puces restent rattachées à leurs consignes, comme dans Hemlibra p. 97. Un retour que le tri et le repli PNG ne résolvent pas reste bloquant pour un document autorisé.
- **Intégrité** — Les exclusions restent traçables. Un PNG référencé doit être lisible et son SHA‑256 vérifiable. La publication porte sur la validation technique. La fidélité médicale reste à évaluer.

Le diagramme suit la [qualification](../src/drug_data_sync/bdpm/rcp_ema_qualification.py), la [projection EMA](../src/drug_data_sync/bdpm/rcp_ema_sections.py) et le [workflow de publication](../src/drug_data_sync/bdpm/rcp_ema_workflow.py). Voir [la commande d’extraction et le bilan consolidé](../README.md#extract-rcp-html-and-pdf).
