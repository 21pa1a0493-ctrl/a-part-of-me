FROM python:3.12-slim
WORKDIR /app
COPY server.py server_family.py companion_core.py gateway.py personality.txt ./
RUN useradd --create-home pocket
USER pocket
ENV PORT=10000 PYTHONUNBUFFERED=1
EXPOSE 10000
CMD ["python", "-u", "gateway.py"]
