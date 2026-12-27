# The analyst's sandbox: Python with pandas. Runs with no network, so everything it needs is baked in.
FROM python:3.12-slim
RUN pip install --no-cache-dir pandas==2.2.3
