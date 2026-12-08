# MCS-COP protocol notes

Status: frozen for the first real-transfer release

Evidence: `docs/archive/transfer_code/pg_mcs.py` and operator-confirmed non-production checks

Secrets: none. Dataset RIDs, tokens, and operational hostnames from reference scripts are omitted.

For field locations, screenshots, authentication limitations, and connection-check interpretation,
see the [MSS and MCS-COP credential guide](foundry-credentials.md).

## Role in this release

MCS-COP supports both Foundry file extraction and destination uploads. Health checks list files
using the default dataset RID; without one, the connection remains untested. Read the full result
message: a not-found response can currently produce a connected status without verifying dataset
access. Catalog inspection lists the configured dataset and branch.

## Endpoint and authentication

- Base URL comes from the user credential `endpoint` field. The adapter removes a trailing `/`
  and preserves any path prefix before appending the API route. Use the approved HTTPS origin,
  or an operator-supplied gateway base; do not paste a dataset page or full API request URL.
- Production requires HTTPS. Redirects are disabled.
- Authentication header: `Authorization: Bearer <token>`.
- Connect timeout: 10 seconds. Read/write timeout: 120 seconds.

## Dataset model

Same Foundry object model as MSS: dataset RID, branch, and source file path(s) or destination
filename. The RID may come from the credential, a saved route, or a dataset the signed-in user
creates in an authorized Foundry folder from **Pipelines**.

## Read contract

MCS-COP uses the same branch-aware file listing and download contract documented in
[mss.md](mss.md#read-contract). Source routes accept CSV and Parquet files, apply the same bounded
streaming and source-size limits, and report a local schema/count manifest when Foundry does not
provide portable remote metadata.
The shared adapter also preserves exact Decimal scales and normalized ISO time values, accepts
schema-bearing empty files, and rejects selections with no supported files. Dataset creation uses
the credential-generation checks described in [MSS notes](mss.md#write-contract).

## Write contract

Identical to MSS:

```
POST /api/v2/datasets
POST /api/v2/datasets/{dataset_rid}/files/{file_name}/upload?branchName={branch}&transactionType=UPDATE
Content-Type: application/octet-stream
```

Data Mover uses the committed v2 upload first. An HTTP 400 receives one compatibility retry with
the legacy `preview=true` query used by older NIPR Foundry deployments; network timeouts are not
retried because publication may already have occurred. If the v2 resource returns 404, Data Mover
tries the stable v1 dataset contract for that operation.

Dataset creation sends a JSON name and parent folder RID and requires create permission in that
folder. Uploads stream Snappy Parquet bytes. HTTP 2xx is success. No separate publish API is
documented for this release. Timed-out creation or upload is `publish_uncertain`.

Optional default RID/branch on the credential may be used to validate access during Test connection.
The destination locator branch is sent explicitly on upload; datasets created in Data Mover use the
new dataset's default `master` branch.

## Errors and TLS

Same mapping and TLS bootstrap as [mss.md](mss.md). Shared HTTP fixtures live under `tests/fixtures/providers/`.
