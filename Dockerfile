FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt requirements-dev.txt ./
ARG DEV=0
RUN pip install -r requirements.txt && if [ "$DEV" = "1" ]; then pip install -r requirements-dev.txt; fi
COPY app app
COPY migrations migrations
COPY tools tools
COPY tests tests
COPY alembic.ini pytest.ini entrypoint.sh coach.bootstrap.example.yaml ./
RUN useradd --system --uid 10001 app && sed -i 's/\r$//' entrypoint.sh && chmod +x entrypoint.sh
USER app
CMD ["./entrypoint.sh"]
