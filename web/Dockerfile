# Build stage
FROM node:18-alpine AS build

WORKDIR /app

# Copy package files
COPY package.json package-lock.json* ./

# Install dependencies
RUN npm install

# Copy source code
COPY public ./public
COPY src ./src

# Build React app (config will be loaded at runtime, not build time)
RUN npm run build

# Production stage - Combined web UI + settings service
FROM python:3.11-slim

# Install nginx, supervisord, and curl (for healthcheck)
RUN apt-get update && \
    apt-get install -y nginx supervisor curl && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# Install Python dependencies for settings service
RUN pip install --no-cache-dir flask flask-cors docker

# Copy built React app from build stage
COPY --from=build /app/build /usr/share/nginx/html

# Copy nginx configuration
COPY nginx.conf /etc/nginx/sites-available/default

# Copy settings service
COPY settings_service.py /app/settings_service.py

# Create supervisord configuration
RUN mkdir -p /var/log/supervisor
COPY supervisord.conf /etc/supervisor/conf.d/supervisord.conf

# Expose ports
EXPOSE 80 4003

HEALTHCHECK --interval=30s --timeout=5s --retries=3 --start-period=10s \
  CMD curl -f http://localhost:80/health || exit 1

# Start supervisord (manages both nginx and settings service)
CMD ["/usr/bin/supervisord", "-c", "/etc/supervisor/conf.d/supervisord.conf"]
