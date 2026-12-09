# CrossExam Supervisor-First Workflow

The workflow supervisor is the entry point for specialist delegation. Once a reader prepares an unclassified document, the supervisor schedules the classifier as its first specialist. The supervisor uses code for predictable handoffs and invokes its LangChain model when a shipment pack needs judgment. Celery executes the scheduled jobs, and the supervisor's A2A client communicates with the specialists over HTTP.

## Flow

```mermaid
flowchart TD
    Upload["User uploads supplier documents"] --> Read["FastAPI → Celery reader workers"]
    Read --> Format{"Structured government JSON?"}
    Format -->|Yes| Parse["Parse fields directly"]
    Format -->|No| Intake["Supervisor dispatches classification"]
    Intake -->|"Celery executes the job and sends an A2A request"| Classify["Classifier agent"]
    Classify -->|"Returns document types and page ranges"| Dispatch["Supervisor dispatches extraction by document type"]
    Dispatch -->|"A2A requests can run in parallel"| Extract["Extraction skills"]
    Extract -->|"Structured fields"| Validate["Validate extraction"]
    Parse --> Group["Group documents into shipment packs"]
    Validate --> Group
    Group --> Match["Match engine checks pack against purchase order and goods receipt"]

    Match --> Routing{"Supervisor checks match result"}
    Routing -->|"Clean pack on default path"| Approved["Approved pack"]
    Routing -->|"Invoice missing"| Wait["Wait for invoice"]
    Routing -->|"Pack needs a routing decision"| Supervisor["Supervisor model evaluates evidence"]
    Supervisor <-->|"A2A request and reconciliation report"| Reconcile["Reconciler agent"]
    Supervisor --> Route{"Supervisor validates route<br/>against latest match result"}
    Route -->|"Clean"| Approved
    Route -->|"Invoice missing"| Wait
    Route -->|"Human review"| Manual["Manual pack review in the UI"]
    Route -->|"Investigate"| Investigate["Supervisor dispatches investigation"]
    Investigate -->|"A2A request"| Resolver["Exception resolver agent"]
    Resolver -->|"Task pauses in INPUT_REQUIRED"| Review["Reviewer approves, edits, or rejects pending actions"]
    Review --> Resume["API records the decision.<br/>Supervisor schedules the same A2A task to resume."]
    Resume -->|"A2A follow-up"| Resolver
    Manual --> Outcome{"Pack outcome"}
    Resolver -->|"Investigation result"| Outcome
    Outcome -->|"Approved"| Approved
    Outcome -->|"Rejected or held"| Closed["Reject or keep in review"]
    Approved --> Export["ERP CSV export"]
```

## How A2A extraction requests run in parallel

Example with a scanned bundle containing an invoice, a packing list, a lorry receipt, a quality certificate, and a credit note. Time runs from top to bottom. The colored lanes show extraction jobs that can overlap.

```mermaid
sequenceDiagram
    participant S as supervisor
    participant Q as Celery queue in Redis
    participant W1 as Worker thread 1
    participant W2 as Worker thread 2
    participant W3 as Worker thread 3
    participant W4 as Worker thread 4
    participant W5 as Worker thread 5
    box Shared A2A specialist service
        participant C as classifier
        participant I as extractor_invoice
        participant H as extractor_shipping
        participant V as extractor_quality
        participant J as extractor_adjustment
        participant R as reconciler
        participant E as exception_resolver
    end
    participant D as PostgreSQL

    S->>C: A2A classification request
    C-->>S: Five document segments
    S->>Q: Queue one extraction job per segment

    par Invoice
        rect rgb(219, 234, 254)
            Q-->>W1: Invoice job
            W1->>I: A2A POST for invoice
            I-->>W1: Invoice fields
            W1->>D: Save validated extraction result
        end
    and Packing list
        rect rgb(220, 252, 231)
            Q-->>W2: Packing list job
            W2->>H: A2A POST for packing list
            H-->>W2: Packing list fields
            W2->>D: Save validated extraction result
        end
    and Lorry receipt
        rect rgb(254, 243, 199)
            Q-->>W3: Lorry receipt job
            W3->>H: A2A POST for lorry receipt
            H-->>W3: Lorry receipt fields
            W3->>D: Save validated extraction result
        end
    and Quality certificate
        rect rgb(237, 233, 254)
            Q-->>W4: Quality certificate job
            W4->>V: A2A POST for quality certificate
            V-->>W4: Certificate fields
            W4->>D: Save validated extraction result
        end
    and Credit note
        rect rgb(252, 231, 243)
            Q-->>W5: Credit note job
            W5->>J: A2A POST for credit note
            J-->>W5: Credit note fields
            W5->>D: Save validated extraction result
        end
    end

    Note over Q,D: When all documents in the batch reach a terminal state, Celery queues grouping.
    Note over S,D: After grouping and matching, supervisor evaluates packs that need judgment.
    opt Supervisor needs more evidence
        S->>R: A2A reconciliation request
        R-->>S: Report and proposed document links
        Note over S,D: CrossExam verifies the links and reruns the match engine.
    end
    opt Validated route calls for investigation
        S->>Q: Queue investigation
        Q-->>W1: Investigation job
        W1->>E: A2A investigation request
        E-->>W1: Finding or pause for approval
    end
```

The supervisor queues the jobs one by one. **The worker threads create the parallelism.** Each available thread picks up its own job and makes an independent HTTP request to the same A2A extraction endpoint. The endpoint uses the document type to select the extractor. Packing lists and lorry receipts share the agent name `extractor_shipping` and run as separate jobs with different output schemas. Each thread waits for its own response, so requests can overlap and finish in any order.

Docker Compose configures **six job slots per agent worker container**. If all slots are busy, additional jobs wait in Redis. Actual overlap depends on which threads are free and the shared model rate limit. The batch advances to grouping when all of its documents reach a terminal state, including documents that failed processing. [Dispatch loop](app/agents/supervisor.py#L48) · [Worker tasks](app/workers/tasks.py#L100) · [Batch completion check](app/services/pipeline.py#L315)

## How agents communicate over A2A

The supervisor runs in the Celery agent worker. Its A2A client calls the shared specialist service over HTTP. The diagram shows the caller, endpoint, and agent selected for each request.

```mermaid
sequenceDiagram
    participant U as Reviewer in the UI
    participant API as CrossExam API
    participant Q as Celery queue in Redis
    participant S as supervisor in Celery agent worker
    participant A as Specialist A2A server
    participant DB as PostgreSQL

    Note over S,A: On the first call to each skill, the client discovers its Agent Card.
    opt Agent Card absent from client cache
        S->>A: GET /{skill}/.well-known/agent-card.json
        A-->>S: Skill and HTTP+JSON interface
        Note over S: Validate the configured endpoint and cache discovery
    end
    Q-->>S: Classification job after pages are read
    S->>A: POST /classify/message:send with page texts
    A->>A: Run classifier
    A-->>S: COMPLETED with document types and page ranges
    S->>Q: Queue one extraction job per segment
    Q-->>S: Each free worker thread takes an extraction job
    par Invoice
        S->>A: POST /extract/message:send with invoice type and text
        A->>A: Run extractor_invoice
        A-->>S: COMPLETED with invoice fields
    and Shipping document
        S->>A: POST /extract/message:send with packing list, lorry receipt, or e-way bill type
        A->>A: Run extractor_shipping
        A-->>S: COMPLETED with shipping document fields
    and Quality certificate
        S->>A: POST /extract/message:send with quality certificate type
        A->>A: Run extractor_quality
        A-->>S: COMPLETED with certificate fields
    and Credit or debit note
        S->>A: POST /extract/message:send with credit or debit note type
        A->>A: Run extractor_adjustment
        A-->>S: COMPLETED with adjustment fields
    end
    S->>DB: Validate and save each extraction

    Q-->>S: Pack job after grouping
    S->>S: Run matching and invoke supervisor model when judgment is needed
    opt Supervisor model needs more evidence
        S->>S: Call the run_reconciler LangChain tool
        S->>A: POST /reconcile/message:send with pack context
        A->>A: Run reconciler
        A-->>S: COMPLETED with report and proposed document links
        S->>S: Verify links and rerun the deterministic match engine
    end

    opt Validated route requires investigation
        S->>Q: Queue investigation
        Q-->>S: Investigation job with pack context
        S->>A: POST /investigate/message:send with pack context
        A->>A: Run exception_resolver
        A-->>S: INPUT_REQUIRED with proposed actions
        S->>DB: Save pending actions for the review queue
        U->>API: Approve, edit, or reject pending actions
        API->>DB: Check reviewer permissions and record decisions
        API->>Q: Queue resume through the supervisor
        Q-->>S: Resume job with saved decisions
        S->>A: POST /investigate/message:send with same taskId and contextId
        A->>DB: Verify recorded decisions and load the checkpoint
        A->>A: Resume exception_resolver
        A-->>S: COMPLETED, or INPUT_REQUIRED if more review is needed
    end
```

Each request includes a message ID. Extraction requests include the segment text and document type. All four extractor families share the `/extract/message:send` endpoint, which selects the agent using that type. The specialist returns the task state and structured artifact in the HTTP response. The approval follow-up uses a new message ID and keeps the original task and context IDs. PostgreSQL stores replies so a repeated message ID can return the recorded response. [A2A client](app/agents/a2a.py) · [A2A server](app/agents/a2a_server.py)

## Specialist handoffs

| Specialist | How the supervisor delegates | What comes back |
| --- | --- | --- |
| `classifier` | Schedules classification when page text is ready | Document types and page ranges |
| `extractor_invoice` | Schedules invoice extraction | Structured invoice fields |
| `extractor_shipping` | Schedules packing list, lorry receipt, or e-way bill extraction | Structured fields for the specific shipping document |
| `extractor_quality` | Schedules quality certificate extraction | Structured certificate fields |
| `extractor_adjustment` | Schedules credit note or debit note extraction | Structured adjustment note fields |
| `reconciler` | The `supervisor` model calls it through its LangChain tool when it needs more evidence | A reconciliation report and proposed document links. CrossExam verifies the links and runs the match engine again. |
| `exception_resolver` | Schedules investigation when the validated route calls for it | A finding, or an A2A task in `INPUT_REQUIRED` with proposed actions. The review API records the decision and the supervisor schedules a resume on the same task. |

Extraction validation failures can trigger one retry with a stronger model.

PostgreSQL stores document and pack state, A2A task replies, and review decisions awaiting delivery. The match engine calculates payable amounts and constrains routing. The review and export paths apply the existing approval and export rules.

## Run and verify

Docker Compose starts the internal specialist service and configures the agent worker to use it. For a manual setup, see the [A2A configuration and startup instructions](README.md#agent-to-agent-delegation).

The supervisor-first implementation passed all 26 tests. A separate-process smoke test with the scripted model processed 51 files into 10 shipment packs, resumed an approved investigation, queued a supplier email, and exported 2 invoices. A repeat export returned zero rows. Live model calls and GKE deployment remain unverified.

## Source files

- [Supervisor dispatch and routing](app/agents/supervisor.py)
- [A2A specialist endpoints](app/agents/a2a_server.py)
- [Celery execution](app/workers/tasks.py)
- [End-to-end verification](tests/test_end_to_end.py)
