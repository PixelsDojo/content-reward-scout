FROM mcr.microsoft.com/playwright/python:v1.49.1-noble

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Persistent profile will be mounted at /data
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
ENV PROFILE_DIR=/data/browser-profile

CMD ["python", "scout.py"]
