# Use Data Mover

A **connection** lets Data Mover read from or write to a provider with your permissions. A
**pipeline** saves a source, a destination, and the write mode. A **run** executes the pipeline and
records its status and result.

- [Sign in](#sign-in)
- [Run your first transfer](#run-your-first-transfer)
- [Set up or edit a connection](#connections)
- [Build and run a pipeline](#build-a-pipeline)
- [Manage your account or administer the app](#account-and-administrator-pages)

## Start here

### Sign in

Open the Data Mover URL provided by your organization. Sign in with an approved account or select
**Continue with organization sign-in** if your deployment uses it. If registration is available,
select **Request an account**, follow the email instructions, and wait for an administrator to
approve your request. If you have an invitation, follow its link to set up your account.
If the link is incomplete, open the full link in your email. For a missing password reset link,
request a new one from the sign-in page.

On password sign-in, **Show password** lets you check the value you typed. If the page stays on
**Loading Data Mover**, enable JavaScript and reload. Contact your deployment administrator if the
page still does not load.

### What you can see and change

- **Pipelines** holds your pipeline definitions and transfer history.
- **Connections** shows your saved credentials, provider status, and connection checks.
- **Account** holds your profile, sessions, and account activity.
- Administrators also have **Team**, **Audit log**, and **Diagnostics**. They can manage access
  and review security events while each connection's saved credentials remain private to its owner.

## Run your first transfer

Use the [local demo](../README.md#explore-the-demo) for this walkthrough. Sign in with the printed
demo credentials and check that the PostgreSQL card in **Connections** says **Connected**.
The demo uses local provider emulators and synthetic data.

1. Save the following text as `regions.csv`.

   ```csv
   id,region
   1,west
   2,east
   ```

2. Open **Pipelines** and choose **New pipeline**. Enter a **Pipeline name**, for example
   `Regional inventory import`.
3. In **Source**, choose **CSV file** as the provider and upload `regions.csv`. Select
   **Review source schema**. You should see two columns and a completed review with no findings.
4. In **Destination**, choose **PostgreSQL**. The schema list loads by itself. Choose `public`.
   In **Table**, choose **Create a new destination…**. Enter an unused **New table name**, such as
   `demo_regions`. Keep **Write mode** on `append` and leave the optional key fields blank.
5. Select **Save pipeline**. In **Your pipelines**, find the saved row and select **Run**.
6. Wait for **Transfer succeeded** in the transfer panel. Confirm that the source is `regions.csv`,
   the destination is your new table, and **Loaded rows** is 2. Expand **Run schema and row counts**
   for the saved schemas and counts.

![A completed CSV-to-PostgreSQL run with its endpoints, stages, and loaded-row count](screenshots/react-transfer.jpg)

Click the pipeline name in **Your pipelines** and select **Open** next to an entry under
**Recent transfers** to review it again.

## Connections

Open **Connections**, find the provider card, and select **Set up connection** or **Edit credentials**.

| Provider | Where to find its settings |
| --- | --- |
| MSS or MCS-COP | [Foundry endpoint, token, dataset and branch](providers/foundry-credentials.md) |
| PostgreSQL | [Host, database, username, password, and SSL settings](providers/postgres-credentials.md) |
| Databricks | [Workspace URL, token, and compute settings](providers/databricks-credentials.md) |

Saving a new connection stores the encrypted bundle and runs its connection check. To edit a
saved connection, enter only the fields you want to change and choose **Save changes**. A blank
field or **Keep saved value** preserves the encrypted value. Use **Clear saved value** or
**Reset to default** where offered. If you change the endpoint or trust settings, enter the
credential again so it is saved for the new trust context.

Submitting the same normalized bundle keeps the saved values and check result. An expiry-only
edit or a change to Databricks startup consent keeps the previous check without contacting the
provider. A change to the Databricks token, workspace, or compute resets startup to manual. See
the [Databricks operator guide](providers/databricks.md) for live transfer and writer requirements.

### Finding connection values

Use the provider links above and obtain credentials through your organization's approved process.
Use a credential with access to the exact objects you plan to read or write. Data Mover removes
its stored copy when you delete a connection. Revoke or rotate the provider credential at the
provider.

## Connection status

Each provider card shows its latest status. Select **Test connection** to check the saved bundle
again without changing it.

- **Not configured** means the account has no saved credential for that provider.
- **Untested** means the app could not establish readiness. A Foundry connection can show this
  status before you configure a default dataset RID.
- **Connected** means the provider check completed. For MSS and MCS-COP, read the full message.
  A branch and file count confirms file listing on that branch. If the message says the default
  dataset was not found, verify the endpoint, token, dataset RID, branch, and permissions before
  using the connection. In the demo, the check uses a local emulator.

### Token expiry

Where available, the connection card shows a saved token expiry and where the date came from.
Treat it as a reminder to rotate or verify the token. Update an entered expiry from **Edit
credentials**, or select **Clear entered expiry**. After rotating a token, save the replacement
and check the connection again.

## Build a pipeline

Choose **Pipelines → New pipeline**. Give the pipeline a name, select a source and destination,
review the source schema, choose a write mode, and select **Save pipeline**. You can choose most
remote providers once their connections show **Connected**. Others are marked **not connected**. An
untested Foundry destination can be chosen when it is eligible to create its first dataset.

The save bar stays in view and names the next step while **Save pipeline** is unavailable. If a
save fails, the reason appears there too. Data Mover asks before it discards unsaved pipeline changes.
If your session ends while you edit, choose **Sign in on a new tab** and come back. Your changes stay
on the page.

### Choose the source

In **Source**, choose the provider. Its catalog loads by itself. Use the refresh button beside a
list to load it again. For PostgreSQL, select a schema and table. For MSS or MCS-COP, select a dataset and file and check **Source branch**. For Databricks,
choose the catalog, schema, and table. You can also [upload a CSV](#upload-and-inspect-a-csv).

Select **Review source schema** once the selection is complete. **Schema and sensitive-data
findings** lists the detected column types and findings. Review them before you save. For each
finding that allows a decision, choose **Hash values** or **Remove column**. A table-level block
requires you to choose an allowed source. Data Mover checks the source again during the run and
can block destination writes if findings are unresolved. Use **Destination type for** a column
when you need a compatible type override.

### Choose the destination

In **Destination**, choose a provider, then select an existing object or
**Create a new destination…** where offered. For PostgreSQL, use a schema and a table name. For
Foundry, use a dataset, branch, and Parquet filename. For Databricks, use a catalog, schema, and
table. The destination must differ from the selected source.

To create a Foundry dataset, select **Create a Foundry dataset**, enter **Parent folder RID** and
**Dataset name**, then select **Create dataset**. The credential needs permission to create
datasets in that folder. If the connection changes during creation and the app cannot confirm
the result, check Foundry before retrying.

### Choose a write mode

The editor shows the modes available for your destination. Review the impact before running.

| Mode | Effect |
| --- | --- |
| `append` | Adds rows. A new PostgreSQL destination is created on its first run. |
| `upsert` | Matches rows on an existing PostgreSQL primary or unique key. Use **Review destination keys** and choose whether to keep or update matching rows. |
| `replace` | Replaces the contents of the selected table or publishes a replacement for the selected Foundry file. Check the exact target first. |
| `create` | Creates a new Databricks table when the writer and deployment settings permit it. |

When creating a PostgreSQL table, use **New table key** if you need to choose source columns for
the primary key or specify an auto-increment key. Review provider-specific
[PostgreSQL rules](providers/postgres.md), [Foundry publication rules](providers/mss.md), or
[Databricks write requirements](providers/databricks.md#writer-behavior-and-recovery) before writing
to a shared destination.

## Upload and inspect a CSV

Choose **CSV file** in **Source**, select a file, then choose **Review source schema**. The app
stores the upload for your account. CSV is source-only. When you edit a saved pipeline, check the
filename below the file picker. Choose another file only to replace that upload.

Use a UTF-8 `.csv` file up to 5 MiB. Include a header with up to 200 unique, non-empty column
names and use a consistent column count. Comma, semicolon, tab, and pipe delimiters are supported.
Review inferred types and sensitive-data findings. If a column flagged for SSN patterns holds
ordinary ID numbers, choose **Not sensitive, keep values** after checking it.
If the matching values change later, the run stops before writing and you review the source again.
Identifiers with leading zeros are kept as text.

Timestamp columns support six fractional digits (microseconds). Extra digits must all be zero.
If a timestamp requires finer precision, the app stops so you can review the source data.
See the [pipeline lifecycle](data-pipelines.md) for the conversion rules.

## Save and reuse pipelines

Select **Save pipeline** after reviewing the source and destination. Find the saved pipeline
under **Your pipelines**. Use **Edit** to change it or **Run** to execute its saved definition.
To change only the name, edit the name and save. The source does not need another review.

**Last run** shows the newest result for each pipeline. Select it to open that run, or use
**Last result** to list only pipelines whose last run failed or succeeded, that are running now, or
that never ran.
Choose **⋯ → Delete pipeline** to delete a saved pipeline.

Select the pipeline name to see **Recent transfers**. Each run keeps the source and destination
from its own submission, even after you edit the pipeline. To find your transfers after deleting
a pipeline, open **Deleted pipeline runs** above the saved routes and choose **Open** beside a run.
You can't retry a transfer after its pipeline is deleted.

## Run a transfer

Select **Run** on the saved pipeline. If that pipeline is already running, Data Mover asks before it
starts or retries a second transfer. The transfer panel opens at the top of the page and shows the source and
destination, current stage, measured row counts, impact, and recorded events. Open **Run schema
and row counts** for the source and destination schemas, available counts, and observed changes.
The verification label explains which evidence the provider supplied. When a run fails, the panel
starts with the cause and says whether any rows were kept. The run ID is under **Timing and run ID**.

If live updates are interrupted, the transfer may still be writing. Choose **Refresh transfer**
to check the same run. Wait for current destination and verification details before submitting
another transfer.

Use **Request cancellation** while a run is active and watch for the recorded final status.
If Data Mover offers **Retry with new run**, first review the failure and its destination impact.
For uncertain publication or a required review, inspect the destination before choosing
**I reviewed destination state**. Follow the [reconciliation steps](runbooks/pipeline-worker.md#reconciliation-review)
before attempting another write.

### Transfer lifecycle

| Status or stage | What to do |
| --- | --- |
| Queued or validating | Wait while the app picks up the run and checks readiness. |
| Extracting, loading, or verifying | Follow progress and avoid editing the destination during the run. |
| Succeeded | Check destination impact, verification, and the run's saved counts. |
| Blocked, failed, or cancelled | Read the recorded cause and impact before submitting more work. |
| Reconciliation required | Work with the operator to inspect the destination and record its state. |

## Appearance and accessibility

The app follows your computer's light or dark setting until you use the header's **Toggle color
theme** control, which saves your choice. Accounts created before this version keep their saved theme. To move directly to the main area by keyboard,
press Tab on page entry and activate **Skip to main content**.

## Local seeded demo

Follow the [README setup](../README.md#explore-the-demo) and run `make demo`. Open the printed URL
and sign in with the printed account. The seeded PostgreSQL, MSS, MCS-COP, and Databricks
connections use local emulators. Create and inspect a test transfer using the
[first-transfer walkthrough](#run-your-first-transfer).

## Account and administrator pages

**Account** shows personal details, active sessions, and recent account events. Password
deployments also let you change your password there. Use **Sign out** in the header to end the
current session.

In **Team**, administrators manage account access and send invitations. Invitations default to
**User**. Before sending an **Administrator** invitation, confirm the recipient and access shown.

### Make an existing user an administrator

Find the active, verified user in **Team** and select **Promote**. Local-password users need a
password set. Review the account and privileges, then select **Make administrator** in the
confirmation dialog. Their current sessions end and the role is available when they sign in again.
If the response is interrupted, check the refreshed directory before trying again. Review
`admin.user.roles_changed` in **Audit log** when you need the recorded role change.

### Review application events

In **Audit log**, use **Event type or reference** and the outcome selector, then choose **Filter**.
Select **Details** to review the event and its reference. Filters and page number are kept in the URL.
Saved-credential use and session renewals are left out. Select **Show routine events** or search for
the event type to see them. Failed ones are always listed.
Account events for the signed-in user are also available under **Account**.

### Run readiness checks

Select **Start readiness check** in **Diagnostics**. If a finished check's support report
fails to load, choose **Retry report** to fetch it without starting another check. Review the cost
notice before starting a check that can start Databricks compute. For a PostgreSQL scratch transfer, route matrix, resource
hold, or support report, follow the [diagnostics runbook](runbooks/diagnostics.md).

## More help

Use [Troubleshooting](troubleshooting.md) for setup, connection, and transfer issues. When asking
for help, share the app's support reference or run ID through your approved support channel.
