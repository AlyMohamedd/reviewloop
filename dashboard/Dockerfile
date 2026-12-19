FROM node:25-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY index.html tsconfig.json vite.config.ts ./
COPY src ./src
# The type check includes the tests, which the image does not need.
RUN npx vite build

# Runs as uid 101, without root.
FROM nginxinc/nginx-unprivileged:1.31-alpine-slim
# Security fixes published since the base image was built (ticket M3-06).
USER root
# The base image pins nginx to the version it was built with; drop the pins so that the fixed nginx is installed.
RUN sed -i -E 's/^(nginx[a-z-]*)=.*/\1/' /etc/apk/world \
    && apk upgrade --no-cache
USER 101
# A template: the nginx image fills in ${API_UPSTREAM} and ${NGINX_LOCAL_RESOLVERS}
# at start (only variables that exist; nginx's own $variables are left alone).
# The resolver is the first one in /etc/resolv.conf (Docker's DNS in Compose, the
# cluster DNS in Kubernetes). nginx does not use search domains, so in Kubernetes
# API_UPSTREAM is the service's full name.
COPY nginx.conf /etc/nginx/templates/default.conf.template
ENV NGINX_ENTRYPOINT_LOCAL_RESOLVERS=1 \
    API_UPSTREAM=http://api:8081
COPY --from=build /app/dist /usr/share/nginx/html
