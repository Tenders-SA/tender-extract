# Layout Extraction Contract — Authoritative Specification

> **Status**: Draft — awaiting approval.
> **Created**: 2026-08-04
> **Scope**: `POST /v1/analysis-layout` and its alias `POST /v2/extract-layout`
> **Companion spec (main app)**: `tendersa/.kiro/specs/tender-extract-v2-contract-alignment/`

---

## 1. Why this document exists

The main application's page-aware layout extraction fails on every call. The
service is **not** at fault for the extraction itself — a live instance returns
`HTTP 200` with correct, complete page data. The failures are contract
mismatches between this repo and the consumer, and they were able to happen
because **the layout contract was never written down here**:

- `docs/openapi.json` documents only `/health` and `/v1/extract`.
- `docs/API_REFERENCE.md` does not mention either layout route.
- `/v2/extract-layout` is registered with `include_in_schema=False`, so it is
  invisible to every generated artifact.

Meanwhile the main repo held a document (`docs/specs/tender-extract-v2-extract-layout.md`)
describing a *different* contract — snake_case, `schema_version: 2`, profile
`v2-layout-pymupdf` — that this service never implemented. A client was written
against that document, and nothing compared the two.

**This file is the authority for the layout wire contract.** The main app's
document is corrected to match it.

---

## 2. The routes are one handler

```python
@router.post("/v2/extract-layout", response_model=V2ExtractResponse, ...)
@router.post("/v1/analysis-layout", response_model=V2ExtractResponse, ...)
async def extract_layout(request: Request, payload: dict[str, Any]) -> V2ExtractResponse
```

`/v2/extract-layout` is a **pure alias** of `/v1/analysis-layout`: same handler,
same request model, same response model, same `schema_version`. There is no
behavioural "v2".

This must stay explicit. The name `/v2/extract-layout` invites the assumption
that it returns a v2 schema; it does not, and that assumption is precisely what
caused the outage.

---

## 3. Request

`Content-Type: application/json`. There is **no multipart upload** on the layout
routes — the document is always fetched by URL. (`/v1/extract` accepts
`UploadFile`; the layout routes do not.)

| Field (snake_case) | Alias (camelCase) | Type | Required | Notes |
|---|---|---|---|---|
| `url` | `url` | string | **yes** | Must pass the host allowlist (§6) |
| `document_id` | `documentId` | string | no | Defaults to the document's SHA-256 |
| `file_name` | `fileName` | string | no | Provenance; else inferred from the URL path |
| `max_pages` | `maxPages` | int | no | `1 … UPPER_MAX_PAGES` |
| `max_characters` | `maxCharacters` | int | no | `1 … UPPER_MAX_CHARACTERS` |
| `timeout_ms` | `timeoutMs` | int | no | `1 … UPPER_TIMEOUT_MS` |
| `ocr_enabled` | `ocrEnabled` | bool | no | Accepted and **ignored** — no OCR provider |
| `include_tables` | `includeTables` | bool | no | Default `true` |
| `include_coordinates` | `includeCoordinates` | bool | no | Default `true` |

**Both casings are accepted** on the request: `ContractModel` sets
`populate_by_name=True`, so field names and camelCase aliases both bind. Unknown
fields are rejected (`extra="forbid"`).

### Budget ceilings — the cause of the production 400

| Constant | Value (default env) | Derivation |
|---|---|---|
| `GUNICORN_TIMEOUT` | `120` s | `gunicorn.conf.py` |
| `SUPERVISOR_MARGIN_MS` | `10000` | fixed |
| `MAX_APPLICATION_TIMEOUT_MS` | **`110000`** | `(120 × 1000) − 10000` |
| `UPPER_TIMEOUT_MS` | **`110000`** | `min(V2_TIMEOUT_MS_LIMIT, MAX_APPLICATION_TIMEOUT_MS)` |
| `UPPER_MAX_PAGES` | `500` | `V2_MAX_PAGES_LIMIT` |
| `UPPER_MAX_CHARACTERS` | `2000000` | `V2_MAX_CHARACTERS_LIMIT` |

The main app sends `timeout_ms: 300000` by default
(`document-layout-extraction.service.ts`, `intel-scraper/utils/pdf-processor.ts`).
`300000 > 110000`, so `V2ExtractRequest` validation fails and the router returns:

```
HTTP 400 {"detail": {"code": "invalid_request", "message": "Invalid extraction request"}}
```

The ceiling is correct — a request cannot outlive its Gunicorn worker. The
problems are that the ceiling is **undiscoverable** and the error is
**undiagnosable**. Both are addressed in §7.

---

## 4. Response

**The response is camelCase.** `ContractModel` sets `alias_generator=_to_camel`
and `serialize_by_alias=True`; the routes set `response_model_by_alias=True`.

Captured verbatim from a live extraction of a 3-page PDF (text elided):

```json
{
  "schemaVersion": 1,
  "documentId": "3c6ba8fa…f844",
  "contentSha256": "3c6ba8fa…f844",
  "extractionProfile": "v1-pymupdf-layout",
  "plainText": "TENDER NOTICE RFQ-2026-000 …",
  "sourceFileName": "sample.pdf",
  "warnings": [],
  "budget": {
    "configuredMaxPages": 200,
    "configuredMaxCharacters": 500000,
    "configuredTimeoutMs": 80999,
    "totalPages": 3,
    "processedPages": 3,
    "unknownPageCount": 0,
    "includedPageCount": 3,
    "excludedPageCount": 0,
    "excludedPageNumbers": [],
    "exclusionReasons": [],
    "includedCharacterCount": 150,
    "totalMembers": 1,
    "processedMembers": 1,
    "excludedMembers": 0,
    "inputWasTruncated": false
  },
  "members": [
    {
      "archiveFileName": null,
      "memberFileName": "sample.pdf",
      "mimeType": "application/pdf",
      "contentSha256": "3c6ba8fa…f844",
      "status": "extracted",
      "pages": [1, 2, 3],
      "knownPageCount": 3,
      "blockCount": 3,
      "warnings": ["low_meaningful_character_count:45", "requires_ocr"]
    }
  ],
  "pages": [
    {
      "page": 1,
      "text": "TENDER NOTICE RFQ-2026-000 …",
      "markdown": "## TENDER NOTICE RFQ-2026-000 …",
      "contentSha256": "933f0a89…fc95",
      "extractionMethod": "digital",
      "extractionConfidence": 0.5613,
      "isBlank": false,
      "scanned": false,
      "requiresOcr": true,
      "imageCoverage": 0.0,
      "sourceFileName": "sample.pdf",
      "sourceMemberName": null,
      "warnings": ["low_meaningful_character_count:45", "requires_ocr"],
      "blocks": [
        {
          "id": "p1-b0",
          "kind": "heading",
          "text": "TENDER NOTICE RFQ-2026-000 Closing date 2026-09-01",
          "readingOrder": 0,
          "coordinates": { "x": 0.121008, "y": 0.071467, "width": 0.486995, "height": 0.01795 }
        }
      ],
      "tables": []
    }
  ],
  "partial": false
}
```

### Identity fields

| Field | Value | Meaning |
|---|---|---|
| `schemaVersion` | `1` | **Not 2.** Both routes return `1`; they are one handler. |
| `extractionProfile` | `"v1-pymupdf-layout"` | Consumers must pass this through verbatim into index identity — never substitute an expected value. |

### Coordinates are normalized

`x`, `y`, `width`, `height` are `0.0 … 1.0`, top-left origin — **not** absolute
points. The main repo's document showed absolute values (`"x": 72`), which would
have been misread as points. Consumers validating `0 ≤ v ≤ 1` are correct.

### `configuredTimeoutMs` is the worker budget, not the request

Note `configuredTimeoutMs: 80999` for a request of `90000`. `router.py` derives a
cooperative worker budget (`remaining_seconds * 900`) and passes the modified
payload into `run_extraction`, so `Budget.configured_timeout_ms` reports the
**internal** budget, not what the caller configured. This is misleading for a
field named "configured". Tracked in §7.5.

---

## 5. Known defect — `null` breaks single-file documents

**This is the defect that matches the reported symptom.** For a single (non-archive)
document, `service.py` sets:

```python
page_obj.source_member_name = member_name if archive_file_name else None
member = Member(archive_file_name=archive_file_name, ...)   # None
```

Pydantic serializes `None` as `null` (no `exclude_none` is set). The consumer's
zod schema declares these `.optional()`, and **zod `.optional()` accepts
`undefined`, not `null`**. So the consumer's parse fails:

```
pages.0.sourceMemberName   invalid_type: expected string, received null
pages.1.sourceMemberName   invalid_type: expected string, received null
pages.2.sourceMemberName   invalid_type: expected string, received null
members.0.archiveFileName  invalid_type: expected string, received null
```

For a **ZIP archive** both fields are real strings and the same schema parses
cleanly. Hence: **archives work, plain PDFs fail** — "mostly not working".

### Fix

Set `response_model_exclude_none=True` on both layout route decorators so unset
optionals are omitted rather than null:

```python
@router.post("/v2/extract-layout", response_model=V2ExtractResponse,
             response_model_by_alias=True, response_model_exclude_none=True)
@router.post("/v1/analysis-layout", response_model=V2ExtractResponse,
             response_model_by_alias=True, response_model_exclude_none=True)
```

This is the one response-shape change in this spec. It is safe in the required
direction: every affected field is already optional to the consumer, and removing
a `null` key can only turn a parse failure into a success. The consumer is
independently relaxing `.optional()` → `.nullish()`, so neither repo depends on
the other's deploy order.

---

## 6. URL allowlist

`_is_allowed_url` (`app/main.py`) permits:

- `etenders-api.tenders-sa.org`, `docs.tenders-sa.org`, `www.etenders.gov.za`,
  `etenders.gov.za`, `ocpo.treasury.gov.za`, `secure.csd.gov.za`
- any `*.docs.tenders-sa.org`
- any `*.r2.cloudflarestorage.com`
- anything added via the `ALLOWED_URL_HOSTS` env var

A blocked host returns `422 "URL host is not allowed for extraction"`. Because
the router maps non-504 fetch failures that do not start with `"Failed to fetch URL"`
to `invalid_remote_document` **with the original status**, an allowlist rejection
surfaces to the caller as a `422`, not a `403` — worth documenting so it is not
mistaken for a malformed document.

---

## 7. Required changes

### 7.1 Publish the contract (R7)
Remove `include_in_schema=False` from `/v2/extract-layout`; regenerate
`docs/openapi.json` covering both layout routes; document them in
`docs/API_REFERENCE.md`.

### 7.2 Advertise capabilities (R4)
`GET /v1/analysis-layout/capabilities` (aliased at `/v2/extract-layout/capabilities`)
returning ceilings, defaults, `supported_schema_versions`, `ocr_available`, and
`extraction_profile`, so the caller clamps instead of guessing.

### 7.3 Diagnosable 400s (R6)
Include the rejected **field names** and the current `limits` in the 400 detail.
Names only — never echo values, so a malformed URL is not reflected back.

### 7.4 Omit `None` optionals (R10)
Per §5.

### 7.5 Report the caller's configured budget truthfully
`Budget.configured_timeout_ms` should report the timeout the **caller**
configured (post-clamp), with the internal worker budget exposed separately if it
is useful. A field named `configured*` that reports an internal derivation is a
trap for anyone reasoning about truncation.

### 7.6 Golden fixture + contract test (R8)
Commit a deterministic sample PDF and the `by_alias=True` response it produces;
assert the live response matches. The main app parses the same file through its
real client. Renaming one field must fail CI in **both** repos.

---

## 8. Explicitly not changing

- Response casing stays **camelCase**. The consumer's working client and zod
  schemas already speak it; switching to snake_case would break the one path
  that functions today.
- `SCHEMA_VERSION` stays `1`. Bumping it to satisfy a client constant would break
  `/v1/analysis-layout`, whose consumer asserts `z.literal(1)`. The client is
  being changed to negotiate a supported set instead.
- `EXTRACTION_PROFILE` stays `"v1-pymupdf-layout"`. It describes what the service
  actually does; the consumer must carry it through rather than assume a value.
- No OCR. `ocr_enabled` remains accepted-and-ignored, with scanned pages reported
  through `requiresOcr`.
- No change to extraction logic, page numbering, the archive walker, or budget
  accounting.

---

## 9. Verification

```bash
pip install fastapi pydantic pymupdf httpx uvicorn python-multipart

python3 -c "
import fitz
doc = fitz.open()
for i in range(3):
    doc.new_page().insert_text((72, 72), f'TENDER NOTICE RFQ-2026-00{i}')
doc.save('sample.pdf')"

python3 -m http.server 8100 --bind 127.0.0.1 &
ALLOWED_URL_HOSTS=127.0.0.1 python3 -m uvicorn app.main:app --port 8080 &

# Reproduces the production 400
curl -s -X POST http://127.0.0.1:8080/v2/extract-layout -H 'Content-Type: application/json' \
  -d '{"url":"http://127.0.0.1:8100/sample.pdf","timeout_ms":300000}' -w '\n%{http_code}\n'

# Within the ceiling: 200, camelCase, and nulls that break the consumer (§5)
curl -s -X POST http://127.0.0.1:8080/v2/extract-layout -H 'Content-Type: application/json' \
  -d '{"url":"http://127.0.0.1:8100/sample.pdf","timeout_ms":90000}' \
  | python3 -m json.tool | grep -E 'schemaVersion|sourceMemberName|archiveFileName'
```

**Post-fix**: the first call still returns 400 (the ceiling is real) but with
`fields` and `limits`; the second returns a body containing **no `null` values**;
`pytest -v` is green with `test_v2_extract_layout.py` and
`test_analysis_layout_regressions.py` unmodified.
