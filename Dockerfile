FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd --uid 10001 app && mkdir data && chown app data
COPY policies ./policies
USER app
EXPOSE 8000
CMD ["uvicorn", "--factory", "hr_agent.app:from_environment", "--host", "0.0.0.0", "--port", "8000"]
