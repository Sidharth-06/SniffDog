import { Layout } from './components/Layout';
import { findRoute } from './routes';

/** One page of the site. Each path is pre-rendered to its own HTML file; the browser hydrates the same page. */
export default function App({ path }: { path: string }) {
  const route = findRoute(path);
  return <Layout path={route.path}>{route.render(route.path)}</Layout>;
}
