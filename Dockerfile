# İsteğe bağlı (Linux sunucuya taşımak için). Docker bu bilgisayarda kurulu değil; test edilmedi.
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY kpo ./kpo
ENV KPO_HOST=0.0.0.0 KPO_DATA_DIR=/data
VOLUME /data
EXPOSE 8765
CMD ["python", "-m", "kpo"]
