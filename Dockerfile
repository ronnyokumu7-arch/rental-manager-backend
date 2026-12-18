FROM python:3.11-slim

# Prevent Python from writing .pyc files and buffer stdout/stderr for real-time logs
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install system dependencies required by your stack 
# (psycopg2, cryptography, weasyprint, pyppeteer/chromium, etc.)
# NOTE: libgdk-pixbuf-xlib-2.0-0 replaces libgdk-pixbuf2.0-0 in Debian Trixie+
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    libffi-dev \
    libcairo2 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libgdk-pixbuf-xlib-2.0-0 \
    shared-mime-info \
    libmagic1 \
    chromium \
    fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for Docker layer caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Copy startup script and make it executable
COPY start.sh /app/start.sh
RUN chmod +x /app/start.sh

# Create a non-root user for security
RUN useradd -m appuser && chown -R appuser:appuser /app
USER appuser

# ❌ REMOVED: EXPOSE 8000
# Render dynamically assigns the PORT environment variable. 
# Hardcoding EXPOSE causes Render's external port scanner to fail 
# if it checks port 8000 while the app binds to the dynamic $PORT.

# Run the startup script (handles migrations and starts uvicorn on 0.0.0.0:$PORT)
CMD ["/app/start.sh"]