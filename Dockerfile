FROM mcr.microsoft.com/playwright/python:v1.49.1-noble

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN apt-get update && apt-get install -y --no-install-recommends xvfb x11vnc novnc websockify \
 && rm -rf /var/lib/apt/lists/*

COPY . .

# Persistent profile will be mounted at /data
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
ENV PROFILE_DIR=/data/browser-profile

CMD ["bash", "start.sh"]
