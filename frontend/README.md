This is a [Next.js](https://nextjs.org) project bootstrapped with [`create-next-app`](https://nextjs.org/docs/app/api-reference/cli/create-next-app).

## Analysin API configuration

The browser calls only this app's route handlers under `/api/...`
(`src/app/api/**`). They forward each request to the Analysin FastAPI backend
and add the service token on the server (`src/lib/server/analysin-api.ts`).

Set two server-only environment variables, for example in `frontend/.env.local`
(git-ignored; never commit it):

| Variable | Example | Meaning |
|---|---|---|
| `ANALYSIN_API_BASE_URL` | `http://127.0.0.1:8000` | Base URL of the FastAPI backend, without `/api/v1` |
| `ANALYSIN_SERVICE_TOKEN` | — | The backend's `SERVICE_TOKEN`, sent as `Authorization: Bearer …` |

- Do not prefix either with `NEXT_PUBLIC_`: that would put the value in the
  browser bundle.
- Both are read at request time. Restart `npm run dev` after changing
  `.env.local`.
- If either is missing, every `/api/...` route answers `503` with error code
  `frontend_not_configured`.
- Never give this app `ROBOT_SERVICE_TOKEN`: it belongs to the UiPath robot only.

## New Analysis: screenshot workflow runs

The primary flow on `/analyses/new` (`src/components/new-analysis/workflow-run-flow.tsx`):

1. Upload the screenshot (`POST /api/screenshots`).
2. Create a workflow run (`POST /api/workflow-runs`, one `Idempotency-Key` per screenshot intake,
   reused on retry). The run id goes into the address as `?run=…`.
3. Poll `GET /api/workflow-runs/{id}` while the UiPath robot claims the run and reads the chart.
4. In `AWAITING_CONFIRMATION`, confirm the robot's candidate or enter the market by hand
   (`POST /api/workflow-runs/{id}/confirm`; accepted once). The robot submits the analysis job.
5. Poll until `COMPLETED`, then `GET /api/workflow-runs/{id}/report` (unified report v1).

`POST /api/workflow-runs/{id}/cancel` stops a run at any non-terminal step. Only these five website
routes are proxied; the robot's endpoints (claim, extraction, stage, fail, report) are not.
The browser never calls vision extraction or creates an analysis job in this flow. The direct
`POST /api/analysis-jobs` form remains as a closed "fallback" panel without a screenshot section.

Tests (offline; compiled with the project's TypeScript, run with `node --test`): `npm test`.

## Getting Started

First, run the development server:

```bash
npm run dev
# or
yarn dev
# or
pnpm dev
# or
bun dev
```

Open [http://localhost:3000](http://localhost:3000) with your browser to see the result.

You can start editing the page by modifying `app/page.tsx`. The page auto-updates as you edit the file.

This project uses [`next/font`](https://nextjs.org/docs/app/building-your-application/optimizing/fonts) to automatically optimize and load [Geist](https://vercel.com/font), a new font family for Vercel.

## Learn More

To learn more about Next.js, take a look at the following resources:

- [Next.js Documentation](https://nextjs.org/docs) - learn about Next.js features and API.
- [Learn Next.js](https://nextjs.org/learn) - an interactive Next.js tutorial.

You can check out [the Next.js GitHub repository](https://github.com/vercel/next.js) - your feedback and contributions are welcome!

## Deploy on Vercel

The easiest way to deploy your Next.js app is to use the [Vercel Platform](https://vercel.com/new?utm_medium=default-template&filter=next.js&utm_source=create-next-app&utm_campaign=create-next-app-readme) from the creators of Next.js.

Check out our [Next.js deployment documentation](https://nextjs.org/docs/app/building-your-application/deploying) for more details.
