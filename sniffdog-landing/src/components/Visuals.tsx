/** A real artifact: the change a proven fix makes to its Git file. */

export function DiffBlock() {
  const rows: Array<[string, string]> = [
    [' ', '# managed by Argo CD'],
    [' ', 'replicaCount: 2        # keep in sync with the HPA floor'],
    [' ', 'resources:'],
    [' ', '  limits:'],
    ['-', '    memory: 64Mi'],
    ['+', '    memory: 96Mi'],
  ];
  return (
    <figure className="diff">
      <div className="diff-head">
        <span>deploy/checkout/values.yaml</span>
        <em>sniffdog/fix/fc_9a1c</em>
      </div>
      <pre>
        {rows.map(([k, line], i) => (
          <span key={i} className={k === '+' ? 'add' : k === '-' ? 'del' : ''}>
            <i>{k}</i>{line}{'\n'}
          </span>
        ))}
      </pre>
      <figcaption>Comments and formatting are preserved. Only the verified value changes.</figcaption>
    </figure>
  );
}
