# BailQuiz — System Architecture

**Reference Specification:** [problemStatement.md](file:///c:/Users/touhe/Downloads/BailQuiz/docs/problemStatement.md)  
**Technology Stack (Free Tools Only):** Python 3.12, `pandas`, BM25, FastEmbed, local persistent ChromaDB, a free instruction model or approved free-tier API, Streamlit, and free Render hosting.

---

## 1. Offline Ingestion

The offline ingestion pipeline prepares a verified, privacy-safe study index from [BailQuiz_Project_Dataset.xlsx](file:///c:/Users/touhe/Downloads/BailQuiz/data/BailQuiz_Project_Dataset.xlsx) without ever indexing unverified summaries or unredacted names. Using Python 3.12 and `pandas`, candidate rows are filtered by `case_id`, `bail_type`, and `bail_cancellation_case`, then matched via `source_filename` to their original full-text judgments. Only judgments whose legal issue, court decision (including whether a cancellation request was granted or refused), and stated reasoning are verified move forward.

Next, all accused names and aliases are redacted and replaced with neutral roles such as `"the applicant"`. Any case where an identity cannot be safely removed is withheld. Verified, redacted judgments are split into passages while retaining their `case_id`, topic label, and page or paragraph reference, and then indexed locally using BM25 for keyword matching and FastEmbed embeddings in a persistent ChromaDB store.

```mermaid
flowchart TD
    A["Load workbook<br/>BailQuiz_Project_Dataset.xlsx<br/>with Python 3.12 and pandas"] --> B["Filter candidate cases<br/>by case_id, bail_type,<br/>and bail_cancellation_case"]
    B --> C["Match source_filename<br/>to original judgment"]
    C --> D{"Verified judgment<br/>and outcome found?"}
    D -- "No" --> E["Exclude unverified<br/>candidate case"]
    D -- "Yes" --> F["Redact accused names<br/>and aliases to neutral roles"]
    F --> G{"All names safely<br/>removed?"}
    G -- "No" --> E
    G -- "Yes" --> H["Split text into passages<br/>with case_id, topic, and<br/>page or paragraph reference"]
    H --> I["Index only verified,<br/>redacted passages in<br/>BM25 and ChromaDB with FastEmbed"]
```

---

## 2. Online Retrieval

When a student opens the Streamlit interface, the app first validates the request against the two supported first-release topics (**Anticipatory bail** and **Bail cancellation**). Unclear prompts ask the student to choose between the two topics, while unrelated requests, personal legal advice, bail outcome predictions, application drafting, and prompt-injection attempts are declined safely.

For a valid topic, the retriever selects **one** verified `case_id` and queries BM25 and ChromaDB strictly within that single case so facts from different judgments never mix. A free instruction model or approved free-tier API receives only those redacted passages and generates a 2–4 sentence explanation plus exactly three distinct Q&As. Before anything is shown, the validation layer checks every question premise and answer against its cited passage from the active `case_id`, confirms three distinct Q&As, and scans for any remaining accused names or aliases. If validation fails, the app retries once with one other verified case on the same topic; if the second case also fails, it displays `"No verified quiz is available for this topic yet."`

```mermaid
flowchart TD
    S1["Student submits topic<br/>or prompt in Streamlit"] --> S2{"Supported bail<br/>study topic?"}
    S2 -- "Unclear" --> S3["Ask student to choose<br/>Anticipatory bail or<br/>Bail cancellation"]
    S2 -- "Unsupported or<br/>advice/prediction" --> S4["Decline request safely<br/>and explain supported<br/>study topics"]
    S2 -- "Valid topic" --> S5["Select one verified<br/>case_id on topic"]
    S5 --> S6["Retrieve redacted passages<br/>from that case_id only<br/>via BM25 and ChromaDB"]
    S6 --> S7["Generate 2-4 sentence<br/>explanation and 3 Q&As<br/>via free model or API"]
    S7 --> S8{"Check premises, answers,<br/>citations, 3 distinct Q&As,<br/>and zero accused names"}
    S8 -- "Pass" --> S9["Display quiz cards,<br/>Reveal answer, and<br/>View evidence"]
    S8 -- "Fail" --> S10{"First failure<br/>for this topic?"}
    S10 -- "Yes, retry once" --> S11["Select one other<br/>verified case_id<br/>on same topic"]
    S11 --> S6
    S10 -- "No, second failure" --> S12["Show fallback message:<br/>No verified quiz is available<br/>for this topic yet."]
```
