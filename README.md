# TaskFlow — Distributed Job Processing & ML Task Scheduler

[![TaskFlow CI](https://github.com/charan300804/Task-Flow/actions/workflows/ci.yml/badge.svg)](https://github.com/charan300804/Task-Flow/actions)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![React 18](https://img.shields.io/badge/React-18-61DAFB.svg)](https://reactjs.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

TaskFlow is a production-grade, fault-tolerant distributed job processing platform and machine learning task scheduler built with **FastAPI**, **Redis**, **PostgreSQL**, **MinIO (S3)**, **Prometheus + Grafana**, and **React + TypeScript**.

It allows users and microservices to submit standalone computational workloads or multi-stage **DAG workflow pipelines** (`preprocessing -> training -> inference`) via an asynchronous REST API. Jobs are enqueued into a **multi-queue Redis architecture**, checked out by **stateless background worker daemons** using **priority scheduling** and **distributed locks**, monitored via **worker heartbeats** and **Prometheus/Grafana alert rules**, automatically retried with **exponential backoff**, quarantined in a **Dead-Letter Queue (DLQ)** when retries exhaust, and persisted in **PostgreSQL** and **MinIO Object Storage**.

---

## 🌟 Key Engineering Features

- **DAG / Workflow Dependencies (`parent -> child`)**: Chain ML and compute pipelines (`DATA_PROCESSING -> ML_PREDICTION -> PYTHON_TASK`) via `POST /api/workflows` or `depends_on` on `POST /api/jobs`. Downstream stages remain `PENDING` until all upstream dependencies reach `SUCCESS`, with topological sort validation, cycle rejection (`400 Bad Request`), and automatic failure/cancellation propagation.
- **Custom Worker Orchestration**: Built directly on Redis primitives (`RPOPLPUSH`, `SET ... NX PX` distributed locks) without framework abstractions hiding internal distributed mechanics.
- **Real ML Prediction Workloads**: Machine learning prediction engine (`RandomForestRegressor` House Price Model) computing batch predictions, feature importances, statistical metrics, and uploading output artifacts to MinIO object storage.
- **Priority Queue Scheduling**: Multi-tiered Redis queues (`critical`, `high`, `default`, `low`, `ml`) processed in priority order with capability matching.
- **Fault Tolerance & Worker Recovery**: Automated heartbeat monitor (5s interval). Automatically detects node crashes (>15s timeout), sets state to `UNHEALTHY`, and recovers/requeues orphan jobs.
- **Configurable Exponential Backoff Retries**: Automatic delay calculation:
  $$\text{delay} = \text{base\_delay} \times 2^{(\text{attempt} - 1)}$$
- **Dead-Letter Queue (DLQ)**: Quarantines jobs exceeding max retry limits with administrative inspection, re-enqueue, and purge APIs (`/api/admin/dead-letter`) plus dedicated dashboard UI.
- **Prometheus & Grafana Alerting**: Live `/api/metrics/prometheus` exporter wired to Prometheus alert rules (`infrastructure/monitoring/alert_rules.yml`) and Grafana Unified Alerting (`infrastructure/monitoring/grafana/alerting/alert_rules.yml`) covering **queue lag**, **worker crashes**, and **DLQ growth**.
- **Idempotency & Cron Schedules**: Client-provided `Idempotency-Key` prevents duplicate submissions, and the `croniter` schedule engine dispatches recurring jobs automatically.

---

## 📐 System Architecture

```mermaid
flowchart TD
    UI[React + TS Dashboard] -->|HTTP / REST| API[FastAPI Gateway]
    API -->|Jobs, DAG Edges, Schedules| DB[(PostgreSQL 16)]
    API -->|Priority Enqueue| REDIS[(Redis 7 Queues & Locks)]
    API -->|Read Artifacts| MINIO[(MinIO / S3 Storage)]

    SCHED[Scheduler & Health Monitor] -->|Heartbeats, Cron & DAG Reconcile| DB
    SCHED -->|Delayed Retries & Ready Children| REDIS

    REDIS -->|RPOPLPUSH Checkout| W1[Worker Node 1]
    REDIS -->|RPOPLPUSH Checkout| W2[Worker Node 2]
    REDIS -->|RPOPLPUSH Checkout| W3[Worker Node 3]

    W1 -->|Upload Artifacts| MINIO
    W2 -->|Upload Artifacts| MINIO
    W3 -->|Upload Artifacts| MINIO

    W1 -->|Trigger Downstream DAG & Status| DB
    W2 -->|Trigger Downstream DAG & Status| DB
    W3 -->|Trigger Downstream DAG & Status| DB

    PROM[Prometheus] -->|Scrape /api/metrics/prometheus| API
    PROM -->|Evaluate Alert Rules| GRAF[Grafana Dashboards & Alerts]
```

---

## 🔗 DAG Workflow & DLQ Execution Lifecycle

### ML Pipeline DAG Orchestration (`preprocessing -> training -> inference`)

```mermaid
flowchart LR
    A[1. Preprocessing<br/>DATA_PROCESSING<br/>Status: QUEUED] -->|SUCCESS| B[2. Model Training<br/>ML_PREDICTION<br/>PENDING -> QUEUED]
    B -->|SUCCESS| C[3. Batch Inference<br/>PYTHON_TASK<br/>PENDING -> QUEUED]
    A -.->|DEAD_LETTER / CANCELLED| D[Downstream Blocked<br/>FAILED / CANCELLED]
    B -.->|DEAD_LETTER / CANCELLED| D
```

### Job State Machine & Dead-Letter Queue (DLQ) Recovery

```mermaid
stateDiagram-v2
    [*] --> PENDING: Created with upstream depends_on
    [*] --> QUEUED: Created with no pending parents
    PENDING --> QUEUED: All parent jobs reach SUCCESS
    PENDING --> FAILED: Upstream parent enters DEAD_LETTER / FAILED
    PENDING --> CANCELLED: Upstream parent cancelled
    QUEUED --> RUNNING: Worker acquires lock & RPOPLPUSH
    RUNNING --> SUCCESS: Execution succeeds & artifact stored
    RUNNING --> RETRYING: Exception & retry_count < max_retries
    RETRYING --> QUEUED: Backoff timer elapsed in Redis ZSET
    RUNNING --> DEAD_LETTER: Retries exhausted / orphan recovery limit
    DEAD_LETTER --> QUEUED: Admin re-enqueue from DLQ UI or API
```

---

## 🖥️ Dashboard UI Guide

The React + TypeScript monitoring dashboard (`frontend/`) provides seven operational views:

| View | Route | Capabilities |
|---|---|---|
| **Overview Dashboard** | `/` | Real-time KPI cards (total/running/queued jobs, success rate, active/unhealthy workers, avg latency), throughput area chart, status donut chart, live cluster nodes, and recent jobs stream. |
| **Jobs Explorer** | `/jobs` | Paginated job queue with status/type filters, cancel/retry/delete actions, and deep links to job execution details. |
| **DAG Workflows** | `/workflows` | Interactive multi-stage pipeline builder with 1-click **ML Pipeline Preset (Preprocess -> Train -> Inference)**, custom stage dependencies, cycle validation feedback, and live stage progression cards. |
| **Job Detail** | `/jobs/:id` | Input payload JSON, MinIO result artifact viewer, attempt audit timeline, and visual **Upstream Parents -> Current Stage -> Downstream Children** DAG lineage. |
| **Worker Nodes** | `/workers` | Registered worker heartbeats, capabilities, active job assignments, completed/failed counters. |
| **Cron Schedules** | `/schedules` | Create, enable/disable, and edit recurring cron expressions (`0 */6 * * *`). |
| **Dead Letter Queue** | `/dead-letter` | Inspect quarantined `DEAD_LETTER` jobs, view exception tracebacks, re-enqueue with reset retry counts, or permanently purge. |
| **System Analytics** | `/metrics` | Workload type distribution charts and direct link to `/api/metrics/prometheus`. |

---

## 📊 Prometheus & Grafana Monitoring & Alerting

Prometheus scrapes `/api/metrics/prometheus` every 5 seconds and evaluates `infrastructure/monitoring/alert_rules.yml`. Grafana provisions datasources, dashboards (`infrastructure/monitoring/grafana/dashboards/taskflow_dashboard.json`), and unified alerting rules (`infrastructure/monitoring/grafana/alerting/alert_rules.yml`).

| Alert Rule | Metric / Expression | Condition | Severity |
|---|---|---|---|
| `TaskFlowHighQueueDepth` | `sum(taskflow_queue_depth{queue_name!="delayed"}) > 50` | `for: 1m` | Warning |
| `TaskFlowQueueLagHigh` | `taskflow_oldest_queued_job_age_seconds > 60` | `for: 1m` | Critical |
| `TaskFlowWorkerCrashDetected` | `taskflow_workers_unhealthy > 0` | `for: 30s` | Critical |
| `TaskFlowNoActiveWorkers` | `taskflow_workers_active == 0` | `for: 1m` | Critical |
| `TaskFlowDLQGrowth` | `delta(taskflow_dlq_jobs[5m]) > 0 or increase(taskflow_dlq_entered_total[5m]) > 0` | `for: 1m` | Warning |
| `TaskFlowDLQThresholdExceeded` | `taskflow_dlq_jobs >= 5` | `for: 1m` | Critical |

---

## 🛠️ Technology Stack

| Layer | Technology |
|---|---|
| **Backend API** | Python 3.12+, FastAPI, Pydantic v2 (`ConfigDict` / `SettingsConfigDict`), SQLAlchemy 2.0 (AsyncPG), Uvicorn |
| **Database** | PostgreSQL 16 (`users`, `jobs`, `job_dependencies`, `job_attempts`, `workers`, `schedules`, `audit_logs`) |
| **Queues & Cache** | Redis 7 (Priority Queues, Distributed Locks, Worker Heartbeats, Delayed ZSETs) |
| **Object Storage** | MinIO / AWS S3 (ML Prediction Result Artifacts, Large Payloads) |
| **ML Engine** | Scikit-Learn (`RandomForestRegressor`), Pandas, NumPy |
| **Frontend** | React 18, TypeScript, Vite, Tailwind CSS, Recharts, Lucide Icons |
| **Observability** | Prometheus (`alert_rules.yml`), Grafana (Provisioned Dashboards & Unified Alerting) |
| **Testing** | Pytest, Pytest-Asyncio, HTTPX `AsyncClient`, Locust Load Tester, GitHub Actions CI |

---

## 🚀 Quick Start (Docker Compose)

```bash
# 1. Clone the repository
git clone https://github.com/charan300804/Task-Flow.git
cd Task-Flow

# 2. Copy environment template (customize secrets for production; never commit .env)
cp .env.example .env

# 3. Launch the full stack (Postgres, Redis, MinIO, Backend, Scheduler, 3 Workers, Frontend, Prometheus, Grafana)
docker compose up --build -d

# 4. Check running containers
docker compose ps
```

### Access Services
- **Dashboard UI**: [http://localhost:3000](http://localhost:3000)
- **FastAPI OpenAPI Docs**: [http://localhost:8000/docs](http://localhost:8000/docs)
- **MinIO Object Console**: [http://localhost:9001](http://localhost:9001) (`minioadmin` / `minioadminpassword`)
- **Prometheus Metrics & Alerts**: [http://localhost:9090](http://localhost:9090)
- **Grafana Dashboards & Alerting**: [http://localhost:3001](http://localhost:3001) (`admin` / `adminpassword`)

### Seed Users
- **Admin**: `admin@taskflow.io` / `admin123`
- **User**: `user@taskflow.io` / `user123`

---

## 💻 Local Development Setup

### Backend
```bash
cd backend
cp .env.example .env
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
pip install -r requirements.txt

# Start API Server
uvicorn app.main:app --reload --port 8000

# Start Worker Daemon (Terminal 2)
python -m app.workers.daemon --worker-id worker-dev-1

# Start Scheduler & DAG Reconciler (Terminal 3)
python -m app.scheduler.monitor
```

### Frontend
```bash
cd frontend
npm install
npm run dev
```

---

## 🧪 Testing & Verification

### Backend Unit & Integration Tests
```bash
cd backend
pytest -v
```

### Frontend TypeScript Check & Production Build
```bash
cd frontend
npm run build
```

### Failure Recovery & Load Testing
```bash
# Test Worker Crash Recovery
python scripts/test_worker_crash.py

# Test Idempotency Key Submission
python scripts/test_idempotency.py

# Execute Locust Load Testing
cd load-tests
locust -f locustfile.py --host=http://localhost:8000
```

---

## 📚 Additional Documentation

- [docs/architecture.md](docs/architecture.md) — Component interactions & queue topology
- [docs/api.md](docs/api.md) — REST API contract & endpoints
- [docs/database.md](docs/database.md) — Relational schema & index rationale
- [docs/failure-handling.md](docs/failure-handling.md) — Retry backoff, orphan recovery & DLQ design
- [docs/scalability.md](docs/scalability.md) — Horizontal worker scaling & throughput notes
