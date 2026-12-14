FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -U -m caller && mkdir /app/data && chown caller:caller /app/data
COPY *.py ./
COPY examples/ ./examples/
USER caller
ENV HOST=0.0.0.0 PORT=8787 PYTHONUNBUFFERED=1
EXPOSE 8787
CMD ["python", "server.py"]
