# agentsearch web image: Next.js production build (standalone output).
# Build context: the repo root.  docker build -f deploy/prod/web.Dockerfile -t agentsearch-web .
FROM node:22-bookworm-slim AS build
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
# public/ may be absent from git (no static assets yet); the runtime stage copies it.
RUN mkdir -p public
# Same origin in production: the reverse proxy sends /v1/* to the API, so the browser uses relative URLs.
# NEXT_PUBLIC_* are inlined at build time; an empty value means relative (see web/lib/api.ts).
# Published under a path (https://host/agentsearch): --build-arg AS_WEB_BASE_PATH=/agentsearch, equal to the path of
# the backend's AS_PUBLIC_URL. Fixed in the build: such an image serves nothing at the root. Default: the root.
ARG AS_WEB_BASE_PATH=""
ENV NEXT_PUBLIC_API_URL="" NEXT_TELEMETRY_DISABLED=1 AS_WEB_STANDALONE=1 AS_WEB_BASE_PATH=$AS_WEB_BASE_PATH
RUN npm run build

FROM node:22-bookworm-slim
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 HOSTNAME=0.0.0.0 PORT=3000
COPY --from=build --chown=node:node /web/.next/standalone ./
COPY --from=build --chown=node:node /web/.next/static ./.next/static
COPY --from=build --chown=node:node /web/public ./public
USER node
EXPOSE 3000
CMD ["node", "server.js"]
