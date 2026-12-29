# DevDuel-2026 — P!NGO frontend

A mobile-first React + TypeScript implementation of the seven supplied P!NGO / Pickr / Pingr Figma screens.

## Tech stack

- React 19 + TypeScript
- Vite
- React Router
- CSS for the pixel-art visual layer

## Run in VS Code

1. Open the `DevDuel-2026` folder in VS Code.
2. Install Node.js 18 or newer.
3. Open the integrated terminal in this folder and run:

   ```bash
   npm install
   npm run dev
   ```

4. Open the local URL printed by Vite (normally `http://localhost:5173`).

## Screen files

| Requested screen | React page file | Route |
|---|---|---|
| onboarding-1 | `src/pages/onboarding-1.tsx` | `/onboarding-1` |
| onboarding-2.1 | `src/pages/onboarding-2.1.tsx` | `/onboarding-2.1` |
| onboarding-2.2 | `src/pages/onboarding-2.2.tsx` | `/onboarding-2.2` |
| Pickr-1 | `src/pages/Pickr-1.tsx` | `/Pickr-1` |
| Home | `src/pages/Home.tsx` | `/home` |
| Pingr-1 | `src/pages/Pingr-1.tsx` | `/Pingr-1` |
| Pingr-2 | `src/pages/Pingr-2.tsx` | `/Pingr-2` |

## Current interactions

- `PLAY!` opens onboarding.
- Onboarding captures a name and student email.
- The Pickr list lets the user select a quest.
- Home links to Pickr and Pingr.
- Pingr lets the user create a new pickup ping.
- Tapping a pending ping marks it completed.
- Demo profile and ping data are saved in browser `localStorage`.

The current data is local demo data so the frontend can be explored before the backend is ready.

## Backend integration

A typed API client is already prepared in `src/services/api.ts`. It exposes user registration, quest retrieval, ping retrieval, ping creation, and ping completion functions. The endpoint paths are placeholders until the backend API contract is finalized.

When the backend is ready:

1. Copy `.env.example` to `.env.local`.
2. Set `VITE_API_BASE_URL` to the backend API base URL.
3. Confirm the endpoint paths and request/response types in `src/services/api.ts` with the backend team.
4. Replace the demo state calls in `src/context/AppProvider.tsx` with the corresponding API calls.

## Build check

```bash
npm run typecheck
npm run build
```

## Notes

- The layout is tuned for a narrow, phone-like viewport and remains centered on desktop.
- The pixel fonts are loaded from Google Fonts; if offline, the CSS falls back to monospace fonts.
- No backend credentials or secrets are included.
