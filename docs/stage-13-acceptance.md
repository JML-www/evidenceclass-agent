# Stage 13 acceptance — security, privacy and multi-tenancy

This stage turns the platform into something that can be handed to other people: every request
is authorized per workspace **and** per role, untrusted media cannot reach the decoder unchecked,
uploaded classroom footage never leaves the machine unless a workspace explicitly allows it, and
deleting a job leaves an auditable trail.

## Deliverables

- `packages/persistence/roles.py` — the four workspace roles (Owner / Analyst / Reviewer / Viewer)
  and the permission matrix. **Undefined permissions are denied** (fail closed).
- `apps/api/main.py`
  - `workspace_role()` + `require_permission()`; every write endpoint is gated — job
    create/start/cancel/retry/rerun, **both upload steps**, review decision, feedback, knowledge
    document, conversation create/delete/ask/message, workspace members, workspace policy.
  - `GET/POST/PATCH/DELETE /api/v1/workspace/members` — member management, Owner only, with the
    invariant that the last Owner cannot be demoted or removed (`409 LAST_OWNER`).
  - `GET/PUT /api/v1/workspace/policy` — per-workspace model egress policy.
  - `DELETE /api/v1/jobs/{job_id}` — writes a deletion audit *first*, then soft-deletes and
    schedules the purge; a second call returns `409 ALREADY_DELETED` rather than 404.
- `packages/object_storage/store.py` — `validate_object_key()` defence in depth (rejects `..`,
  absolute paths, empty segments) applied on both store backends.
- `packages/model_gateway/egress.py` — three-level policy, `guard_external_call()` and
  `is_external_provider()` (unknown providers count as external). Enforced in two places:
  the adapters (`openai_compatible.py`, `funasr_http.py`) at the point the request is sent, and
  the real call sites — `RuntimeWorker._assert_egress_allowed()` (vision) and `_model_answer()`
  (report Q&A) — which read the **workspace** policy.
- `packages/persistence/retention.py` — retention rules for six data categories plus the list of
  surfaces a job deletion must cover.
- `packages/persistence/models.py` — `WorkspacePolicy` and `DeletionAudit` (the latter
  deliberately carries **no foreign keys**, so it survives the purge it records).
- Migrations `f13a0b7c4d21` (workspace_policies) and `f14b1c8d5e32` (deletion_audits).
- `docs/threat-model.md` — ten risk areas, each with mitigations, code locations and residual risk.
- `scripts/accept-stage-13.ps1` — the gate described below.

While closing this stage, an end-to-end video run exposed a real defect and it was fixed here:
`apps/worker/runtime.py` handed the **entire video** to the vision model as
`data:video/mp4;base64,...`, which transformers rejects with an opaque `ValueError`. Video inputs
are now sampled into PNG frames via `packages/media_pipeline` and fed frame by frame (the frame
with the most visible students becomes the primary observation, the rest contribute their regions).

## Run

```powershell
Set-Location -LiteralPath "E:\biomedicine\基于大语言模型的课堂学习行为检测赋能平台-王子豪\evidenceclass-agent"
.\scripts\accept-stage-13.ps1
```

## Expected results (offline, deterministic)

| Check | Expected |
|---|---|
| RBAC matrix | 25 cases green — cross-tenant `X-Workspace-ID` spoof → 403, foreign job id → 403/404, four roles × endpoints, last-Owner protection, promote-then-demote path |
| File safety | 23 cases green — 9 traversal shapes rejected, spoofed PNG/JPEG rejected, oversize rejected, SHA mismatch, expired ticket, cross-tenant upload and download |
| Egress switch | Policy parsing green; both external adapters blocked under `local_only`; **changing the workspace policy flips behaviour** (regression guard) |
| Privacy lifecycle | Delete marks and schedules; purge clears objects and rows; **the audit survives the purge**; purge is idempotent |
| Threat model | All ten required risk areas present in `docs/threat-model.md` |
| Video perception | Sampled frames are real PNG bytes; no `data:video/*` reference is ever produced |

Baseline when this stage was closed: **ruff clean, 315 unit tests passed.**

## Known gaps at close (deliberately not silently claimed)

- **ASR is not wired into the worker.** `packages/media_pipeline/audio.py` exists and is tested,
  but the agent flow only observes frames; a video produces no speech evidence yet.
- **No lock file / SBOM yet.** `pyproject.toml` declares dependencies but the repo has no pinned
  lock; `pip-audit` and secret scanning belong to stage 14.
- **Small-model hallucination.** The local 0.8B model can answer "有学生" for an image with no
  students. Prompt constraints bound the shape of the answer but do not eliminate this; a larger
  model or a "must be literally supported by evidence" post-check is required for production use.
