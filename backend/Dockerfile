FROM python:3.11-slim
WORKDIR /app

# Install Python packages first (faster rebuilds)
COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Copy the app code
COPY backend /app

# Non-root user for safety
RUN useradd -m appuser
USER appuser

# Where data will live on the server
ENV DATA_DIR=/data
ENV PORT=8080
EXPOSE 8080

# Start FastAPI
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port $PORT"]
