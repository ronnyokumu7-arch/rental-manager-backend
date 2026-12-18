#!/bin/bash
set -e

# Render injects the PORT env var (usually 10000). 
# Fallback to 10000 for local Docker runs if not set.
export PORT="${PORT:-10000}"
echo "🔧 Using PORT: $PORT"

# A migration failure is a failed deployment. Never create tables and stamp
# Alembic as current: that hides failures and can corrupt schema state.
alembic upgrade head
echo "✅ Migrations applied successfully."

# Start FastAPI server
echo "Starting application on 0.0.0.0:$PORT with 1 worker..."
exec uvicorn app.main:app --host 0.0.0.0 --port "$PORT" --workers 1