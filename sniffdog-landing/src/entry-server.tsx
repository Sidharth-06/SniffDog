import { StrictMode } from 'react';
import { renderToString } from 'react-dom/server';
import App from './App';
import { FAQ, PLUGIN_REPO, PRICING_FAQ, SITE, SOURCE_REPO, VERSION } from './content';
import { ROUTES } from './routes';

/** One page as HTML, so search engines and link previews get the real content without running JavaScript. */
export function render(path: string): string {
  return renderToString(<StrictMode><App path={path} /></StrictMode>);
}

/** Every page with what goes into its <head>. */
export function routes() {
  return ROUTES.map(({ path, title, description, kind, crumb, updated }) => ({ path, title, description, kind, crumb, updated }));
}

export function site() {
  return { url: SITE, version: VERSION, pluginRepo: PLUGIN_REPO, sourceRepo: SOURCE_REPO, faq: FAQ, pricingFaq: PRICING_FAQ };
}
