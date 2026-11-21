FROM python:3.11-slim

WORKDIR /app
COPY app/ /app/

# 三个服务共用同一镜像，由 compose 以不同 command 启动
EXPOSE 8080 9000 9001
CMD ["python", "orchestrator.py"]
