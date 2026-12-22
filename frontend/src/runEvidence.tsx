type Column = { name: string; data_type: string; nullable: boolean };
type Schema = { columns: Column[]; primary_key: string[] };
type Manifest = { rows: string | null; row_provenance: string; schema_provenance: string; schema: Schema | null };
type Difference = {
  name: string; status: string; source_type: string; destination_type: string;
  source_nullable: string; destination_nullable: string;
};

export type RunSchemaEvidence = {
  source: Manifest;
  destination: Manifest;
  destination_before: Schema | null;
  destination_rows_before: string | null;
  destination_rows_after: string | null;
  destination_row_delta: string | null;
  differences: Difference[] | null;
};
export type PublicationEvidence = {
  title: string;
  message: string;
  tone: 'danger' | 'warning' | 'success' | 'info';
  staged_rows: string;
  target_protected: boolean;
  recovery_pending: boolean;
  releasable: boolean;
  staging_name: string;
};

function Columns({ schema, label }: { schema: Schema | null; label: string }) {
  if (!schema) return <p className="muted">Schema unavailable.</p>;
  return <>
    <p>Primary key {schema.primary_key.join(', ') || '—'}</p>
    <div className="table-wrap"><table aria-label={label}><thead>
      <tr><th>Column</th><th>Type</th><th>Nullable</th></tr>
    </thead><tbody>
      {schema.columns.map(column => <tr key={column.name}>
        <td>{column.name}</td><td>{column.data_type || '—'}</td><td>{column.nullable ? 'Yes' : 'No'}</td>
      </tr>)}
    </tbody></table></div>
  </>;
}

function Snapshot({ label, manifest }: { label: string; manifest: Manifest }) {
  return <section>
    <h4>{label}</h4>
    <p>{manifest.rows ?? '—'} rows · {manifest.row_provenance}</p>
    <p>Schema · {manifest.schema_provenance}</p>
    <Columns label={label} schema={manifest.schema} />
  </section>;
}

const differences = {
  changed: 'Type or nullability changed',
  missing_destination: 'Missing at destination',
  extra_destination: 'Extra destination column',
};

export function RunSchemaDetails({ evidence }: { evidence: RunSchemaEvidence | null }) {
  const changes = evidence?.differences?.filter(row => row.status !== 'match');
  return <details id="pipeline-run-schema-results" className="run-evidence run-schema-details">
    <summary>Run schema and row counts</summary>
    {!evidence ? <p className="muted">This run has no recorded schema or row-count evidence.</p> : <>
      <dl className="run-count-evidence">
        <div><dt>Destination before</dt><dd>{evidence.destination_rows_before ?? 'Unavailable'}</dd></div>
        <div><dt>Destination after</dt><dd>{evidence.destination_rows_after ?? 'Unavailable'}</dd></div>
        <div><dt>Observed change</dt><dd>{evidence.destination_row_delta ?? 'Unavailable'}</dd></div>
      </dl>
      <Snapshot label="Source schema" manifest={evidence.source} />
      <Snapshot label="Destination schema" manifest={evidence.destination} />
      {evidence.destination_before && <section><h4>Destination schema before the run</h4>
        <Columns label="Destination schema before the run" schema={evidence.destination_before} />
      </section>}
      <h4>Schema differences</h4>
      {changes === undefined ? <p className="muted">Comparison unavailable.</p> :
        changes.length === 0 ? <p>No differences in the recorded schemas.</p> :
          <div className="table-wrap"><table aria-label="Schema differences"><thead>
            <tr><th>Column</th><th>Change</th><th>Source</th><th>Destination</th></tr>
          </thead><tbody>
            {changes.map(row => <tr key={row.name}>
              <td>{row.name}</td><td>{differences[row.status as keyof typeof differences] ?? row.status}</td>
              <td>{row.source_type}{row.source_type === '—' ? '' : ` · ${row.source_nullable}`}</td>
              <td>{row.destination_type}{row.destination_type === '—' ? '' : ` · ${row.destination_nullable}`}</td>
            </tr>)}
          </tbody></table></div>}
    </>}
  </details>;
}

export function RunPublicationDetails({ publication }: { publication: PublicationEvidence }) {
  return <section className={`run-evidence publication-evidence publication-${publication.tone}`} aria-live="polite">
    <h3>Databricks publication</h3>
    <strong>{publication.title}</strong>
    <p>{publication.message}</p>
    <small>{publication.staged_rows} staged rows{publication.target_protected && ' · Target protected'}{publication.staging_name && ` · Staging table ${publication.staging_name}`}</small>
  </section>;
}
