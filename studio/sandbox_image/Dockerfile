# The studio's sandbox. It runs with no network, so everything the agent may import is baked in.
# requirements.txt is also what the hosted studio installs in its Vercel sandboxes.
FROM python:3.12-slim
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY studio_kernel.py /usr/local/lib/python3.12/site-packages/studio_kernel.py
