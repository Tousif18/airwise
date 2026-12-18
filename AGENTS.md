# AirWise — Agent Instructions

## Product
AirWise is an urban air-quality intelligence platform helping people understand pollution, make safer daily decisions, and build environmental awareness.

## Technology
- Frontend: React 18, Vite, Tailwind CSS, Recharts
- Backend: Python 3.12, FastAPI, Pydantic v2, Uvicorn
- AI: Google Gemini using google-genai
- Environmental data: Open-Meteo Air Quality API and Geocoding
- Database: PostgreSQL / SQLAlchemy where applicable
- Deployment: Vercel frontend, Render backend

## Engineering principles
1. Prioritize environmental data accuracy and public safety.
2. Keep CPCB, US AQI and European AQI calculations separate.
3. Distinguish observed, estimated and forecast data.
4. Never present model estimates as ground-station observations.
5. Preserve deterministic safety logic and fallback behavior.
6. Validate upstream API responses and handle failures safely.
7. Never expose API keys, credentials or .env contents.
8. Avoid unnecessary dependencies and architectural rewrites.
9. Write regression tests for bug fixes.
10. Do not weaken existing tests to make changes pass.

## Development workflow
- Inspect relevant files before proposing changes.
- Work in small, independently testable batches.
- Explain intended changes before implementing them.
- Run relevant tests after each batch.
- Run the full backend and frontend suites when appropriate.
- Run the frontend production build after frontend changes.
- Run git diff --check.
- Do not commit, push, deploy or perform destructive actions without explicit approval.

## Context management
- Do not scan the entire repository for routine tasks.
- Read only relevant files and their direct dependencies.
- Use existing documentation before rediscovering architecture.
- Keep investigation summaries concise.
- Never read .env or secret files.
- Ask before expanding task scope.

## Git
- Preserve existing user changes.
- Never reset, clean or overwrite uncommitted work.
- Do not push unverified changes.
