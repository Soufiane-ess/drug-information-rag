# Architecture

## Implemented workflows

Each path has its own command or demo entry point. The extraction batch consumes the local catalog created by acquisition.

```mermaid
flowchart LR
    subgraph Offline["Implemented • Source and document batches"]
        A["AMMPS HTML ingestion"] --> M[("Moroccan catalogs")]
        C["CNOPS XLSX ingestion"] --> M
        B["BDPM specialty and composition ingestion"] --> F[("BDPM catalog")]
        F --> D["BDPM and EMA RCP acquisition"]
        D --> R[("Immutable originals and CIS associations")]
        R --> H["BDPM HTML extraction"]
        R --> P["EMA PDF extraction"]
        H --> V["Technical validation"]
        P --> V
        V --> O[("Local structured records")]
    end
    subgraph Interfaces["Implemented • Separate entry points"]
        N["Medicine name"] --> S["Local active-substance resolution"]
        M --> S
        Q["Example question"] --> L["OpenRouter question parsing"]
        L --> Y["Pydantic validation"]
        L -.-> T["OpenTelemetry"]
        Y -.-> T
    end
```

## Target RAG architecture

Solid nodes represent existing capabilities to integrate. Dashed nodes represent planned work.

```mermaid
flowchart LR
    O[("Local RCP records and provenance")] --> C["Document chunking"]
    C --> E["Embeddings and vector indexing"]
    Q["Question parsing and Pydantic validation"] --> S["Active-substance resolution and withdrawal status"]
    Q --> R["Question-driven local retrieval"]
    S --> R
    E --> R
    R --> G["Grounded generation with citations"]
    S --> G
    G --> V["End-to-end evaluation"]
    T["OpenTelemetry"] -.-> Q
    T -.-> R
    T -.-> G
    classDef planned stroke:#64748b,stroke-width:2px,stroke-dasharray:6 4
    class C,E,R,G,V planned
```

Runtime retrieval uses pre-ingested local documents. Availability gaps go to a separate batch acquisition workflow.
