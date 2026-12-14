# SJH.com Ingestion Agent — Hugging Face Spaces (Gradio + Playwright)
FROM python:3.11-slim

# System deps for Playwright Chromium
RUN apt-get update && apt-get install -y \
    wget curl gnupg ca-certificates \
    fonts-liberation libappindicator3-1 libasound2 libatk-bridge2.0-0 \
    libatk1.0-0 libc6 libcairo2 libcups2 libdbus-1-3 libexpat1 \
    libfontconfig1 libgbm1 libgcc1 libglib2.0-0 libgtk-3-0 libnspr4 \
    libnss3 libpango-1.0-0 libpangocairo-1.0-0 libstdc++6 libx11-6 \
    libx11-xcb1 libxcb1 libxcomposite1 libxcursor1 libxdamage1 libxext6 \
    libxfixes3 libxi6 libxrandr2 libxrender1 libxss1 libxtst6 \
    lsb-release xdg-utils \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Playwright's browser lives at one fixed path, whatever user or HOME the
# container runs with. Before 2026-12-14 it was installed under the build
# user's HOME (/home/user/.cache) while Railway runs the worker as root, which
# looks in /root/.cache: run 26 failed 894 of 964 companies with
# "Executable doesn't exist at /root/.cache/ms-playwright/...".
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# Install Python deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The browser the installed (pinned) Playwright expects, plus its system
# libraries, in the same layer chain as the pip install above, so the two
# can never drift apart. Readable by every user.
RUN playwright install --with-deps chromium && chmod -R a+rX /ms-playwright

# Copy application code
COPY . .

# HF Spaces requires uid 1000
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user PATH=/home/user/.local/bin:$PATH


EXPOSE 7860

CMD ["python", "app.py"]
