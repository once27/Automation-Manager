# The dashboard. Build from the repository root:
#   docker build -f deploy/docker/dashboard.Dockerfile -t browserfleet-dashboard .
# The digest is what is pulled, so change it with the tag, and to get the base image's
# security fixes: Docker ignores a tag that has a digest. Both stages use the same one.
FROM node:22-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS build

WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1 DASHBOARD_STANDALONE=1 CI=true
# The version of "packageManager" in package.json.
RUN npm install -g pnpm@10.29.3
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY apps/dashboard/package.json apps/dashboard/package.json
RUN pnpm install --frozen-lockfile --filter "@browserfleet/dashboard..."
COPY apps/dashboard apps/dashboard
RUN pnpm --filter @browserfleet/dashboard build

FROM node:22-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e

WORKDIR /app
# The traced server and what it needs; the static files are not part of the trace.
COPY --from=build /app/apps/dashboard/.next/standalone ./
COPY --from=build /app/apps/dashboard/.next/static ./apps/dashboard/.next/static
COPY deploy/docker/dashboard-entry.cjs ./
# HOSTNAME: Docker sets it to the container's ID, and the server would listen on that only.
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 HOSTNAME=0.0.0.0 PORT=3000
USER node
CMD ["node", "/app/dashboard-entry.cjs"]

# Which release and commit the image was built from. A release passes the three
# build arguments; any other build says "dev". Last, so that they rebuild no layer.
ARG VERSION=dev
ARG REVISION=dev
ARG SOURCE=dev
LABEL org.opencontainers.image.version="$VERSION" \
      org.opencontainers.image.revision="$REVISION" \
      org.opencontainers.image.source="$SOURCE"
