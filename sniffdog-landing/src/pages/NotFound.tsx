export function NotFound() {
  return (
    <section className="frame hero notfound">
      <h1>Page not found</h1>
      <p className="lead">The page you are looking for does not exist or has moved.</p>
      <div className="actions">
        <a className="button" href="/">Go to the home page</a>
        <a className="link" href="/docs">Browse the docs</a>
      </div>
    </section>
  );
}
