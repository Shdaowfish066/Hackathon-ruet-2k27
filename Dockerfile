FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY rule_cache.json* ./
# rule_cache.json above is the bundled seed; journals and the live rule cache go to the state
# dir. On Railway, attach a Volume and point NIGHTWATCH_STATE_DIR at it to survive redeploys.
ENV PORT=8000 NIGHTWATCH_STATE_DIR=/srv/state
# One worker on purpose: all night state lives in this process's memory.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --workers 1 --timeout-keep-alive 75"]
