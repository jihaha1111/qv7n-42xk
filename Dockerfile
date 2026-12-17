FROM python:3.11-slim
WORKDIR /opt/app
COPY src/collector ./collector
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 65534:65534
ENTRYPOINT ["python", "-m", "collector.cli"]
CMD ["demo"]
