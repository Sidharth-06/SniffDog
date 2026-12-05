import { StrictMode } from 'react'
import { createRoot, hydrateRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'

const root = document.getElementById('root')!
// the pre-render step records which page this file is, so 404.html hydrates as the not-found page
const path = root.dataset.path ?? window.location.pathname
const app = <StrictMode><App path={path} /></StrictMode>

// Built pages ship pre-rendered HTML (scripts/prerender.mjs); the dev server does not.
if (root.hasChildNodes()) hydrateRoot(root, app)
else createRoot(root).render(app)
